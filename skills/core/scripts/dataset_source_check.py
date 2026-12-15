#!/usr/bin/env python3
"""dataset_source_check — canonical dataset citation & metadata grounding for Mycelium.

Manages and offline-verifies structured dataset source sidecars at
``data/metadata/<dataset>/source.json`` (schema ``mycelium.dataset_source.v1``):

1. **Ingest-time resolution (online, strictly opt-in CLI ``fetch``):**
   Resolves bibliographic metadata once from GEO quick SOFT, NCBI PubMed E-utilities,
   and/or Crossref using stdlib HTTPS requests and writes a schema-valid
   ``source.json`` atomically via ``mycelium_locks``. Never called during offline
   claim verification.

2. **Ledger-time & standalone verification (100% offline, deterministic):**
   - Discovers ``data/metadata/*/source.json`` (and any explicit
     ``DataAsset.source_file``) safely via ``O_NOFOLLOW`` containment bound into
     the claim's ``SnapshotRegistry``.
   - Silent no-op when a repository has no ``source.json`` files and no explicit
     ``DataAsset.source_file`` declarations.
   - Verifies explicit ``<!-- cite:<asset_id_or_accession> -->...<!-- /cite -->``
     spans in Markdown reports, ``claims.json:data_assets[*].description`` entries,
     and unambiguous accession-paired attributions (parenthetical/bracketed
     co-occurrence, directly adjacent ``Author et al. (YYYY) (ACC)`` /
     ``ACC (Author et al., YYYY)``, and single-accession GFM table rows) without
     false-alarming on unrelated method citations in the same sentence.
   - Flags unregistered public study accessions (``GSE``, ``GDS``, ``PRJNA/E/D``,
     ``SRP/ERP/DRP``, ``E-MTAB/GEOD/...``, ``phs``, ``EGAS/EGAD``, ``PXD``; never
     sample-level ``GSM``/``SRR``) as ``unverified`` once a repository opts into
     ``source.json``.
   - Surfaces active ``metadata_overrides`` (known upstream mislabeling traps) in
     ``claim_ledger.py plan-review`` context packs.

Pure Python 3.9+ runtime-safe stdlib.
"""

from __future__ import annotations

import argparse
import bisect
import datetime
import json
import os
import re
import stat
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import check_md_report as cmr  # noqa: E402
import check_report_values as crv  # noqa: E402
import markdown_fences as fences  # noqa: E402
import mycelium_locks  # noqa: E402

SOURCE_SCHEMA = "mycelium.dataset_source.v1"
MAX_METADATA_DIRS = 500
_MAX_SOURCE_JSON_BYTES = 1 * 1024 * 1024  # 1 MiB safety cap

_SOURCE_ROOT_KEYS = frozenset({
    "schema",
    "asset_id",
    "accession",
    "secondary_accessions",
    "citation",
    "verified_at",
    "verified_via",
    "metadata_overrides",
})
_CITATION_KEYS = frozenset({
    "first_author",
    "authors_short",
    "year",
    "journal",
    "doi",
    "pmid",
    "title",
})
_OVERRIDE_KEYS = frozenset({
    "scope",
    "upstream_label",
    "verified_label",
    "evidence",
    "note",
})

_DOI_STRICT_RE = re.compile(r"^10\.[0-9]{4,9}/\S+\Z")
_PMID_STRICT_RE = re.compile(r"^[0-9]{1,12}\Z")
_ACCESSION_TOKEN_RE = re.compile(r"^[^\s\x00-\x1f]{1,128}\Z")

# Public biological STUDY accessions (excludes sample-level GSM/SRR/ERR/DRR and platforms GPL).
_PUBLIC_STUDY_ACCESSION_RE = re.compile(
    r"(?<![A-Za-z0-9_])("
    r"(?:GSE|GDS)[0-9]{3,}"
    r"|PRJ[NED][ABG][0-9]{4,}"
    r"|[SED]RP[0-9]{5,}"
    r"|E-[A-Z]{4}-[0-9]+"
    r"|phs[0-9]{6}(?:\.v[0-9]+(?:\.p[0-9]+)?)?"
    r"|EGA[SD][0-9]{11}"
    r"|PXD[0-9]{6}"
    r")(?![A-Za-z0-9_])"
)

# Surname (supports hyphenated/apostrophe/particle names and Latin diacritics).
_PARTICLE = r"(?:van|von|de|del|della|da|di|du|la|le|der|den|ter|ten|mac|mc)"
_SURNAME = (
    r"(?:(?:" + _PARTICLE + r"\s+){0,2}"
    r"[A-Z\u00C0-\u024F][A-Za-z\u00C0-\u024F'\u2019-]{1,40})"
)
_ET_AL_RE = re.compile(
    r"(?<![A-Za-z\u00C0-\u024F])(" + _SURNAME + r")\s+et\s+al\.?"
    r"(?:[\s,;]*\(?((?:19|20)[0-9]{2})\)?)?",
)
_TWO_AUTHOR_RE = re.compile(
    r"(?<![A-Za-z\u00C0-\u024F])(" + _SURNAME + r")\s+(?:&|and)\s+"
    + _SURNAME
    + r"[\s,;]*\(?((?:19|20)[0-9]{2})\)?",
)
_SINGLE_AUTHOR_YEAR_RE = re.compile(
    r"(?<![A-Za-z\u00C0-\u024F])(" + _SURNAME + r")(?:,\s*|\s+\()((?:19|20)[0-9]{2})\)?",
)
_NON_AUTHOR_WORDS = frozenset({
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "jan", "feb", "mar", "apr",
    "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "dataset", "study",
    "cohort", "data", "table", "figure", "version", "release", "paper", "preprint",
    "biorxiv", "medrxiv", "arxiv", "nature", "science", "cell", "lancet", "genome",
    "nucleic", "bioinformatics", "communications", "methods", "biotechnology",
    "genetics", "medicine", "supplement", "supplementary", "geo", "ncbi", "sra",
    "ena", "arrayexpress", "bioproject", "zenodo", "figshare",
})
_YEAR_RE = re.compile(r"(?<![0-9])((?:19|20)[0-9]{2})(?![0-9])")
_INLINE_DOI_RE = re.compile(
    r"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?(10\.[0-9]{4,9}/[^\s,;\"'`<>]+)",
    re.IGNORECASE,
)
_INLINE_PMID_RE = re.compile(r"\bPMID\s*:?\s*([0-9]{4,12})\b", re.IGNORECASE)
_INLINE_DOI_ADJ_STR = r"(?:(?i:https?://(?:dx\.)?doi\.org/|doi:\s*))?10\.[0-9]{4,9}/[^\s,;\"'`<>]+"
_INLINE_PMID_ADJ_STR = r"\b(?i:PMID)\s*:?\s*[0-9]{4,12}\b"
_ADJ_ATTR_ITEM_STR = (
    r"(?:"
    + _ET_AL_RE.pattern
    + r"|"
    + _TWO_AUTHOR_RE.pattern
    + r"|"
    + _SINGLE_AUTHOR_YEAR_RE.pattern
    + r"|"
    + _INLINE_DOI_ADJ_STR
    + r"|"
    + _INLINE_PMID_ADJ_STR
    + r")"
)
_LEAD_ADJ_RE = re.compile(
    r"(?:" + _ADJ_ATTR_ITEM_STR + r"[\s,;:\u2013\u2014-]+){0,2}"
    + _ADJ_ATTR_ITEM_STR
    + r"[\s,;:\u2013\u2014-]*\Z"
)
_TRAIL_ADJ_RE = re.compile(
    r"^(?:[\s,;:\u2013\u2014-]+" + _ADJ_ATTR_ITEM_STR + r"){1,3}"
)
_RAW_CITE_HINT_RE = re.compile(r"<!--\s*/?cite(?:[:\s>]|$)", re.IGNORECASE)

# Safe HTTPS endpoints for optional ingest-time metadata lookup.
_FETCH_GEO_RE = re.compile(r"^GSE[0-9]{1,12}\Z")
_FETCH_TIMEOUT_S = 15.0
_FETCH_MAX_BYTES = 2 * 1024 * 1024
_USER_AGENT = "Mycelium-DatasetSource/1.0 (https://github.com/arjunrajlaboratory/mycelium)"


def _safe_utf8_diag(text: Any) -> str:
    return str(text).encode("utf-8", "backslashreplace").decode("utf-8")


def _issue(
    verdict: str,
    code: str,
    target: str,
    message: str,
    **extra: Any,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "verdict": verdict,
        "code": code,
        "target": _safe_utf8_diag(target),
        "message": _safe_utf8_diag(message),
    }
    out.update(extra)
    return out


def _normalize_repo_rel_posix(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "\x00" in s or "<v>" in s or "://" in s:
        return None
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return None
    norm = s.replace("\\", "/")
    if norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _norm_author(name: str) -> str:
    """Accent-folded, whitespace-collapsed lowercase surname for deterministic comparison."""
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = stripped.replace("\u2019", "'").strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def _clean_trailing_doi_punct(raw_doi: str) -> str:
    """Trim trailing prose delimiters while preserving balanced (), [], {} in DOIs."""
    s = raw_doi.strip()
    close_to_open = {")": "(", "]": "[", "}": "{"}
    while s:
        last = s[-1]
        if last in ".,;:":
            s = s[:-1]
            continue
        if last in close_to_open:
            opener = close_to_open[last]
            if s.count(last) > s.count(opener):
                s = s[:-1]
                continue
        break
    return s


def _norm_doi(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^doi:\s*", "", s, flags=re.IGNORECASE)
    return _clean_trailing_doi_punct(s).lower()


def _norm_acc(acc: str) -> str:
    return acc.strip().upper()


@dataclass(frozen=True)
class DatasetSourceRecord:
    """One validated ``mycelium.dataset_source.v1`` record."""

    path: str
    dev_ino: tuple[int, int] | None
    asset_id: str | None
    accession: str
    secondary_accessions: tuple[str, ...]
    citation: dict[str, Any] | None
    verified_at: str | None
    verified_via: str | None
    metadata_overrides: tuple[dict[str, Any], ...]

    @property
    def all_accessions(self) -> tuple[str, ...]:
        return (self.accession,) + self.secondary_accessions

    def citation_signature(self) -> tuple[Any, ...] | None:
        if self.citation is None:
            return None
        return (
            _norm_author(self.citation["first_author"]),
            self.citation["year"],
            _norm_doi(self.citation["doi"]) if self.citation.get("doi") else None,
            self.citation.get("pmid"),
        )


# ---------------------------------------------------------------------------
# Strict validation of mycelium.dataset_source.v1
# ---------------------------------------------------------------------------


def validate_dataset_source_doc(doc: Any, label: str) -> tuple[DatasetSourceRecord | None, str | None]:
    """Validate a parsed JSON object against ``mycelium.dataset_source.v1``."""
    if not isinstance(doc, dict):
        return None, f"{label}: root must be a JSON object"
    if doc.get("schema") != SOURCE_SCHEMA:
        return None, f"{label}: invalid or missing schema marker (expected {SOURCE_SCHEMA!r})"
    unknown = sorted(set(doc) - _SOURCE_ROOT_KEYS)
    if unknown:
        return None, f"{label}: unsupported top-level key(s) {unknown}"

    raw_acc = doc.get("accession")
    if not isinstance(raw_acc, str) or not _ACCESSION_TOKEN_RE.fullmatch(raw_acc.strip()):
        return None, f"{label}: 'accession' must be a non-empty whitespace-free string"
    accession = raw_acc.strip()

    asset_id: str | None = None
    if "asset_id" in doc:
        raw_aid = doc["asset_id"]
        if not isinstance(raw_aid, str) or not raw_aid.strip():
            return None, f"{label}: 'asset_id' must be a non-empty string"
        asset_id = raw_aid.strip()

    secondary: list[str] = []
    seen_acc_norm: set[str] = {_norm_acc(accession)}
    if "secondary_accessions" in doc:
        raw_sec = doc["secondary_accessions"]
        if not isinstance(raw_sec, list):
            return None, f"{label}: 'secondary_accessions' must be a list"
        for idx, item in enumerate(raw_sec):
            if not isinstance(item, str) or not _ACCESSION_TOKEN_RE.fullmatch(item.strip()):
                return None, f"{label}: secondary_accessions[{idx}] must be a non-empty whitespace-free string"
            tok = item.strip()
            ntok = _norm_acc(tok)
            if ntok in seen_acc_norm:
                return None, f"{label}: duplicate accession {tok!r} in secondary_accessions"
            seen_acc_norm.add(ntok)
            secondary.append(tok)

    citation: dict[str, Any] | None = None
    if "citation" in doc:
        raw_cit = doc["citation"]
        if not isinstance(raw_cit, dict):
            return None, f"{label}: 'citation' must be a JSON object"
        unknown_c = sorted(set(raw_cit) - _CITATION_KEYS)
        if unknown_c:
            return None, f"{label}: 'citation' contains unsupported key(s) {unknown_c}"
        fa = raw_cit.get("first_author")
        if not isinstance(fa, str) or not fa.strip():
            return None, f"{label}: 'citation.first_author' must be a non-empty string"
        yr = raw_cit.get("year")
        if isinstance(yr, bool) or not isinstance(yr, int) or not (1900 <= yr <= 2100):
            return None, f"{label}: 'citation.year' must be an integer between 1900 and 2100"
        cit_out: dict[str, Any] = {"first_author": fa.strip(), "year": yr}
        for opt_k in ("authors_short", "journal", "title"):
            if opt_k in raw_cit:
                val = raw_cit[opt_k]
                if not isinstance(val, str) or not val.strip():
                    return None, f"{label}: 'citation.{opt_k}' must be a non-empty string"
                cit_out[opt_k] = val.strip()
        if "doi" in raw_cit:
            val = raw_cit["doi"]
            if not isinstance(val, str) or not _DOI_STRICT_RE.fullmatch(val.strip()):
                return None, f"{label}: 'citation.doi' must match '10.<prefix>/<suffix>' (got {val!r})"
            cit_out["doi"] = val.strip()
        if "pmid" in raw_cit:
            val = raw_cit["pmid"]
            if not isinstance(val, str) or not _PMID_STRICT_RE.fullmatch(val.strip()):
                return None, f"{label}: 'citation.pmid' must be a numeric string (got {val!r})"
            cit_out["pmid"] = val.strip()
        citation = cit_out

    verified_at: str | None = None
    if "verified_at" in doc:
        va = doc["verified_at"]
        if not isinstance(va, str) or not va.strip():
            return None, f"{label}: 'verified_at' must be a non-empty string"
        verified_at = va.strip()

    verified_via: str | None = None
    if "verified_via" in doc:
        vv = doc["verified_via"]
        if not isinstance(vv, str) or not vv.strip():
            return None, f"{label}: 'verified_via' must be a non-empty string"
        verified_via = vv.strip()

    overrides: list[dict[str, Any]] = []
    if "metadata_overrides" in doc:
        raw_ov = doc["metadata_overrides"]
        if not isinstance(raw_ov, list):
            return None, f"{label}: 'metadata_overrides' must be a list"
        for idx, ov in enumerate(raw_ov):
            if not isinstance(ov, dict):
                return None, f"{label}: metadata_overrides[{idx}] must be a JSON object"
            unknown_o = sorted(set(ov) - _OVERRIDE_KEYS)
            if unknown_o:
                return None, f"{label}: metadata_overrides[{idx}] has unsupported key(s) {unknown_o}"
            ov_out: dict[str, Any] = {}
            for req_k in ("scope", "upstream_label", "verified_label", "evidence"):
                val = ov.get(req_k)
                if not isinstance(val, str) or not val.strip():
                    return None, f"{label}: metadata_overrides[{idx}].{req_k} must be a non-empty string"
                ov_out[req_k] = val.strip()
            if "note" in ov:
                if not isinstance(ov["note"], str):
                    return None, f"{label}: metadata_overrides[{idx}].note must be a string"
                if ov["note"].strip():
                    ov_out["note"] = ov["note"].strip()
            overrides.append(ov_out)

    return (
        DatasetSourceRecord(
            path=label,
            dev_ino=None,
            asset_id=asset_id,
            accession=accession,
            secondary_accessions=tuple(secondary),
            citation=citation,
            verified_at=verified_at,
            verified_via=verified_via,
            metadata_overrides=tuple(overrides),
        ),
        None,
    )


# ---------------------------------------------------------------------------
# Safe containment discovery & repository catalog loading
# ---------------------------------------------------------------------------


def _explicit_source_files_for_ledger(ledger: Any, claim: Any | None = None) -> list[tuple[str, str]]:
    """Return ``[(asset_id, raw_source_file), ...]`` declared via ``DataAsset.source_file``."""
    assets = getattr(ledger, "data_assets", None)
    if not isinstance(assets, dict) or not assets:
        return []
    if claim is not None:
        aids = list(getattr(claim, "data_assets", ()) or ())
    else:
        aids = sorted(assets.keys())
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for aid in aids:
        asset = assets.get(aid)
        if asset is None:
            continue
        sf = getattr(asset, "source_file", None)
        if isinstance(sf, str) and sf.strip():
            key = (str(aid), sf.strip())
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


def _scan_metadata_source_candidates(
    repo_root: Path,
    *,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Safely enumerate ``data/metadata/<dataset>/source.json`` paths without following symlinks.

    Returns ``(rel_paths, root_unsafe_issues, scan_contradictions, scan_unverified)``.
    ``root_unsafe_issues`` separates an optional symlinked ``data`` / ``data/metadata``
    root from actual opted-in sidecar errors so repositories without sidecars whose
    ``data`` directory is a symlink remain unaffected.
    """
    root_orig = crv._root_for_traversal(repo_root)
    parent_fd, opened_root, dir_err_kind, dir_detail = crv._open_dir_chain_nofollow(
        root_orig, ("data", "metadata"), "data/metadata"
    )
    if dir_err_kind is not None or parent_fd is None or opened_root is None:
        if dir_err_kind == "missing":
            if snapshot_registry is not None:
                state = crv._probe_contained_state(
                    root_orig, ("data", "metadata"), "data/metadata", expected_root_dev_ino=root_dev_ino
                )
                snapshot_registry.record_probe(
                    rel_key="data/metadata", parts=("data", "metadata"), state=state, root_dev_ino=root_dev_ino
                )
            return [], [], [], []
        if dir_err_kind == "invalid":
            if snapshot_registry is not None:
                state = crv._probe_contained_state(
                    root_orig, ("data", "metadata"), "data/metadata", expected_root_dev_ino=root_dev_ino
                )
                snapshot_registry.record_probe(
                    rel_key="data/metadata", parts=("data", "metadata"), state=state, root_dev_ino=root_dev_ino
                )
            return (
                [],
                [
                    _issue(
                        "contradiction",
                        "metadata_source_unsafe_path",
                        "data/metadata",
                        dir_detail or "data/metadata traverses a symlink or non-directory",
                        source_file="data/metadata",
                    )
                ],
                [],
                [],
            )
        return (
            [],
            [],
            [],
            [
                _issue(
                    "unverified",
                    "metadata_source_unreadable",
                    "data/metadata",
                    dir_detail or "cannot inspect data/metadata",
                    source_file="data/metadata",
                )
            ],
        )

    if root_dev_ino is not None and opened_root != root_dev_ino:
        os.close(parent_fd)
        return (
            [],
            [],
            [
                (
                    "data/metadata",
                    _issue(
                        "contradiction",
                        "source_changed_during_verification",
                        "data/metadata",
                        "repository root changed while scanning data/metadata",
                        source_path="data/metadata",
                    ),
                )
            ],
            [],
        )

    candidates: list[str] = []
    unsafe_dir_issues: list[tuple[str, dict[str, Any]]] = []
    unverified: list[dict[str, Any]] = []
    try:
        try:
            with os.scandir(parent_fd) as entries:
                names: list[tuple[str, bool]] = []
                inspected = 0
                for entry in entries:
                    if inspected >= MAX_METADATA_DIRS:
                        unverified.append(
                            _issue(
                                "unverified",
                                "metadata_scan_cap_exceeded",
                                "data/metadata",
                                f"data/metadata exceeds {MAX_METADATA_DIRS} entries; scan truncated",
                            )
                        )
                        break
                    inspected += 1
                    try:
                        if entry.is_symlink():
                            sym_rel = f"data/metadata/{entry.name}"
                            unsafe_dir_issues.append((
                                sym_rel,
                                _issue(
                                    "contradiction",
                                    "metadata_source_unsafe_path",
                                    sym_rel,
                                    f"dataset metadata directory {sym_rel!r} is a symlink (refusing to traverse)",
                                    source_file=sym_rel,
                                ),
                            ))
                            continue
                        is_real_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        is_real_dir = False
                    if is_real_dir:
                        names.append((entry.name, True))
        except OSError as exc:
            unverified.append(
                _issue(
                    "unverified",
                    "metadata_source_unreadable",
                    "data/metadata",
                    f"cannot enumerate data/metadata: {exc}",
                )
            )
            return [], [], [], unverified

        for subdir_name, _ in sorted(names):
            rel = f"data/metadata/{subdir_name}/source.json"
            parts = ("data", "metadata", subdir_name, "source.json")
            state = crv._probe_contained_state(
                root_orig, parts, rel, expected_root_dev_ino=opened_root
            )
            if state[0] == "absent":
                continue
            candidates.append(rel)
    finally:
        os.close(parent_fd)

    unsafe_dir_issues.sort(key=lambda pair: pair[0])
    return sorted(candidates), [], unsafe_dir_issues, unverified


def _claim_has_metadata_scope(claim: Any) -> bool:
    """Return True if ``claim`` has a Markdown report or declared ``data_assets`` to ground."""
    if getattr(claim, "data_assets", ()):
        return True
    raw_report = getattr(claim, "report", None)
    return (
        isinstance(raw_report, str)
        and bool(raw_report.strip())
        and Path(raw_report.strip()).suffix.lower() in (".md", ".markdown")
    )


def discover_dataset_source_files_for_claim(
    claim: Any,
    ledger: Any,
    repo_root: Path,
    *,
    already_discovered: set[str],
    open_contained_regular_fd_fn: Any,
) -> list[str]:
    """Return existing contained regular ``source.json`` files relevant to ``claim``.

    Uses the exact same claim-scoped resolution as :func:`verify_metadata_bindings`
    so ``claim_dag_eval`` and ``claim_provenance_verifier`` always hash identical sets
    and unrelated sidecars never invalidate unrelated claims.
    """
    if not _claim_has_metadata_scope(claim):
        return []
    _bindings, file_hashes, _c, _u = _evaluate_claim_metadata(
        claim,
        ledger,
        repo_root=repo_root,
        snapshot_registry=None,
        root_dev_ino=None,
    )
    if not file_hashes:
        return []
    out: list[str] = []
    seen_out: set[str] = set(already_discovered)
    for rel in sorted(file_hashes):
        if rel in seen_out:
            continue
        fd, parent_fd, _leaf, _st, err_kind, _detail = open_contained_regular_fd_fn(rel, repo_root)
        if err_kind is None and fd is not None and parent_fd is not None:
            os.close(fd)
            os.close(parent_fd)
            seen_out.add(rel)
            out.append(rel)
    return out


@dataclass
class _SourceCatalog:
    records: list[DatasetSourceRecord]
    by_asset_id: dict[str, DatasetSourceRecord]
    by_accession: dict[str, DatasetSourceRecord]  # keyed by _norm_acc(acc)
    by_path: dict[str, DatasetSourceRecord]
    file_hashes: dict[str, str]
    contradictions: list[dict[str, Any]]
    unverified: list[dict[str, Any]]
    has_any_source_config: bool
    discovery_root_unsafe: list[dict[str, Any]]
    discovery_scan_contradictions: list[dict[str, Any]]
    discovery_scan_unverified: list[dict[str, Any]]
    explicit_asset_to_path: dict[str, str]
    path_contradictions: dict[str, list[dict[str, Any]]]
    path_unverified: dict[str, list[dict[str, Any]]]
    broken_scanned_paths: list[str]
    broken_paths_by_asset_id: dict[str, list[str]]
    broken_paths_by_accession: dict[str, list[str]]
    records_by_asset_id: dict[str, list[DatasetSourceRecord]]
    records_by_accession: dict[str, list[DatasetSourceRecord]]
    conflicts_by_asset_id: dict[str, list[dict[str, Any]]]
    conflicts_by_accession: dict[str, list[dict[str, Any]]]


def _load_source_catalog(
    repo_root: Path,
    *,
    explicit_source_files: list[tuple[str, str]] = (),
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> _SourceCatalog:
    """Discover, read, hash, validate, and index all ``source.json`` sidecars."""
    scanned_paths, root_unsafe, scan_c_pairs, scan_u = _scan_metadata_source_candidates(
        repo_root, snapshot_registry=snapshot_registry, root_dev_ino=root_dev_ino
    )
    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = list(scan_u)
    file_hashes: dict[str, str] = {}
    path_contradictions: dict[str, list[dict[str, Any]]] = {}
    path_unverified: dict[str, list[dict[str, Any]]] = {}
    broken_scanned_paths: list[str] = []
    broken_paths_by_asset_id: dict[str, list[str]] = {}
    broken_paths_by_accession: dict[str, list[str]] = {}
    explicit_asset_to_path: dict[str, str] = {}
    scanned_set = set(scanned_paths)

    global_scan_c: list[dict[str, Any]] = []
    for sym_rel, iss in scan_c_pairs:
        contradictions.append(iss)
        if iss.get("code") == "source_changed_during_verification":
            global_scan_c.append(iss)
        else:
            path_contradictions.setdefault(sym_rel, []).append(iss)
            if sym_rel not in broken_scanned_paths:
                broken_scanned_paths.append(sym_rel)

    # Preserve deterministic order: scanned data/metadata/*/source.json + explicit DataAsset.source_file
    load_targets: list[tuple[str, str | None]] = [(p, None) for p in scanned_paths]
    seen_targets: set[str] = set(scanned_paths)
    has_any_config = bool(scanned_paths or explicit_source_files or scan_c_pairs or scan_u)

    for aid, raw_sf in explicit_source_files:
        norm = _normalize_repo_rel_posix(raw_sf)
        if norm is None:
            iss = _issue(
                "contradiction",
                "metadata_source_unsafe_path",
                f"data_asset:{aid}",
                f"data_asset {aid!r} source_file {raw_sf!r} is not a safe repo-relative path",
                asset_id=aid,
                source_file=_safe_utf8_diag(raw_sf),
            )
            contradictions.append(iss)
            path_contradictions.setdefault(f"data_asset:{aid}", []).append(iss)
            continue
        explicit_asset_to_path[aid] = norm
        if norm not in seen_targets:
            seen_targets.add(norm)
            load_targets.append((norm, aid))

    records: list[DatasetSourceRecord] = []
    by_asset_id: dict[str, DatasetSourceRecord] = {}
    by_accession: dict[str, DatasetSourceRecord] = {}
    by_path: dict[str, DatasetSourceRecord] = {}
    loaded_by_dev_ino: dict[tuple[int, int], DatasetSourceRecord] = {}
    records_by_asset_id: dict[str, list[DatasetSourceRecord]] = {}
    records_by_accession: dict[str, list[DatasetSourceRecord]] = {}
    conflicts_by_asset_id: dict[str, list[dict[str, Any]]] = {}
    conflicts_by_accession: dict[str, list[dict[str, Any]]] = {}

    def _record_path_error(rel_p: str, iss: dict[str, Any], *, is_unverified: bool = False) -> None:
        if is_unverified:
            unverified.append(iss)
            path_unverified.setdefault(rel_p, []).append(iss)
        else:
            contradictions.append(iss)
            path_contradictions.setdefault(rel_p, []).append(iss)
        if rel_p in scanned_set and rel_p not in broken_scanned_paths:
            broken_scanned_paths.append(rel_p)

    for rel, explicit_aid in load_targets:
        text, sha, ident, _parts, err_kind, err_detail = cmr.read_contained_utf8(
            rel,
            repo_root,
            max_bytes=_MAX_SOURCE_JSON_BYTES,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        dev_ino: tuple[int, int] | None = (ident[0], ident[1]) if ident is not None else None
        if sha is not None:
            file_hashes[rel] = f"sha256:{sha}"

        if err_kind == "missing":
            if explicit_aid is not None:
                _record_path_error(
                    rel,
                    _issue(
                        "unverified",
                        "metadata_source_missing",
                        rel,
                        f"data_asset {explicit_aid!r} references missing source_file {rel!r}",
                        asset_id=explicit_aid,
                        source_file=rel,
                    ),
                    is_unverified=True,
                )
            continue
        if err_kind == "changed":
            _record_path_error(
                rel,
                _issue(
                    "contradiction",
                    "source_changed_during_verification",
                    rel,
                    err_detail or f"{rel} changed while verification was in progress",
                    source_file=rel,
                    source_path=rel,
                ),
            )
            continue
        if err_kind in ("unsafe", "invalid"):
            _record_path_error(
                rel,
                _issue(
                    "contradiction",
                    "metadata_source_unsafe_path",
                    rel,
                    err_detail or f"{rel} is not a safe contained regular file",
                    source_file=rel,
                ),
            )
            continue
        if err_kind is not None or text is None:
            if err_kind == "unreadable" and sha is not None:
                _record_path_error(
                    rel,
                    _issue(
                        "contradiction",
                        "metadata_source_invalid",
                        rel,
                        err_detail or f"{rel} is not valid UTF-8 JSON",
                        source_file=rel,
                    ),
                )
            else:
                _record_path_error(
                    rel,
                    _issue(
                        "unverified",
                        "metadata_source_unreadable",
                        rel,
                        err_detail or f"cannot read {rel}",
                        source_file=rel,
                    ),
                    is_unverified=True,
                )
            continue

        if dev_ino is not None and dev_ino in loaded_by_dev_ino:
            by_path[rel] = loaded_by_dev_ino[dev_ino]
            continue

        try:
            doc = crv.load_json_strict_keys(text)
        except (ValueError, RecursionError) as exc:
            _record_path_error(
                rel,
                _issue(
                    "contradiction",
                    "metadata_source_invalid",
                    rel,
                    f"{rel}: failed strict JSON validation ({exc})",
                    source_file=rel,
                ),
            )
            continue

        rec, val_err = validate_dataset_source_doc(doc, rel)
        if val_err is not None or rec is None:
            _record_path_error(
                rel,
                _issue(
                    "contradiction",
                    "metadata_source_invalid",
                    rel,
                    val_err or f"{rel}: invalid dataset source record",
                    source_file=rel,
                ),
            )
            # Preserve validated identity hints so claims referencing this asset_id or
            # accession still surface the malformed sidecar without polluting unrelated claims.
            if isinstance(doc, dict):
                raw_aid = doc.get("asset_id")
                if isinstance(raw_aid, str) and raw_aid.strip():
                    broken_paths_by_asset_id.setdefault(raw_aid.strip(), []).append(rel)
                raw_acc = doc.get("accession")
                if isinstance(raw_acc, str) and _ACCESSION_TOKEN_RE.fullmatch(raw_acc.strip()):
                    broken_paths_by_accession.setdefault(_norm_acc(raw_acc), []).append(rel)
                raw_sec = doc.get("secondary_accessions")
                if isinstance(raw_sec, list):
                    for item in raw_sec:
                        if isinstance(item, str) and _ACCESSION_TOKEN_RE.fullmatch(item.strip()):
                            broken_paths_by_accession.setdefault(_norm_acc(item), []).append(rel)
            continue

        rec_with_ino = DatasetSourceRecord(
            path=rec.path,
            dev_ino=dev_ino,
            asset_id=rec.asset_id,
            accession=rec.accession,
            secondary_accessions=rec.secondary_accessions,
            citation=rec.citation,
            verified_at=rec.verified_at,
            verified_via=rec.verified_via,
            metadata_overrides=rec.metadata_overrides,
        )
        if dev_ino is not None:
            loaded_by_dev_ino[dev_ino] = rec_with_ino
        by_path[rel] = rec_with_ino
        records.append(rec_with_ino)

        if rec_with_ino.asset_id is not None:
            aid_k = rec_with_ino.asset_id
            records_by_asset_id.setdefault(aid_k, []).append(rec_with_ino)
            prev_aid = by_asset_id.get(aid_k)
            if prev_aid is not None:
                iss = _issue(
                    "contradiction",
                    "metadata_source_conflict",
                    aid_k,
                    (
                        f"duplicate dataset source asset_id {aid_k!r} "
                        f"in {prev_aid.path!r} and {rel!r}"
                    ),
                    source_file=rel,
                )
                contradictions.append(iss)
                conflicts_by_asset_id.setdefault(aid_k, []).append(iss)
            else:
                by_asset_id[aid_k] = rec_with_ino

        for acc in rec_with_ino.all_accessions:
            nacc = _norm_acc(acc)
            records_by_accession.setdefault(nacc, []).append(rec_with_ino)
            prev_acc = by_accession.get(nacc)
            if prev_acc is not None:
                if prev_acc.citation_signature() != rec_with_ino.citation_signature():
                    iss = _issue(
                        "contradiction",
                        "metadata_source_conflict",
                        acc,
                        (
                            f"conflicting citation metadata for accession {acc!r} "
                            f"between {prev_acc.path!r} and {rel!r}"
                        ),
                        source_file=rel,
                    )
                    contradictions.append(iss)
                    conflicts_by_accession.setdefault(nacc, []).append(iss)
            else:
                by_accession[nacc] = rec_with_ino

    # Index explicit ledger DataAsset.source_file mappings into by_asset_id so
    # <!-- cite:<asset_id> --> works even for accession-only sidecars, while
    # catching conflicting asset_id mappings across distinct sidecar files.
    for aid, norm_path in explicit_asset_to_path.items():
        rec = by_path.get(norm_path)
        if rec is None:
            continue
        existing = by_asset_id.get(aid)
        if existing is not None:
            same_file = existing.path == rec.path or (
                existing.dev_ino is not None and existing.dev_ino == rec.dev_ino
            )
            if not same_file:
                iss = _issue(
                    "contradiction",
                    "metadata_source_conflict",
                    aid,
                    (
                        f"conflicting asset_id mapping for {aid!r}: data_asset.source_file "
                        f"points to {rec.path!r}, while {existing.path!r} declares asset_id {aid!r}"
                    ),
                    asset_id=aid,
                    source_file=rec.path,
                )
                contradictions.append(iss)
                conflicts_by_asset_id.setdefault(aid, []).append(iss)
                if rec not in records_by_asset_id.setdefault(aid, []):
                    records_by_asset_id[aid].append(rec)
        else:
            by_asset_id[aid] = rec
            if rec not in records_by_asset_id.setdefault(aid, []):
                records_by_asset_id[aid].append(rec)

    return _SourceCatalog(
        records=records,
        by_asset_id=by_asset_id,
        by_accession=by_accession,
        by_path=by_path,
        file_hashes=dict(sorted(file_hashes.items())),
        contradictions=contradictions,
        unverified=unverified,
        has_any_source_config=has_any_config,
        discovery_root_unsafe=root_unsafe,
        discovery_scan_contradictions=global_scan_c,
        discovery_scan_unverified=scan_u,
        explicit_asset_to_path=explicit_asset_to_path,
        path_contradictions=path_contradictions,
        path_unverified=path_unverified,
        broken_scanned_paths=broken_scanned_paths,
        broken_paths_by_asset_id=broken_paths_by_asset_id,
        broken_paths_by_accession=broken_paths_by_accession,
        records_by_asset_id=records_by_asset_id,
        records_by_accession=records_by_accession,
        conflicts_by_asset_id=conflicts_by_asset_id,
        conflicts_by_accession=conflicts_by_accession,
    )


# ---------------------------------------------------------------------------
# CommonMark-aware cite-marker & code-span masking scanner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CiteSpan:
    target: str
    snapshot: str
    start: int
    end: int
    line: int


def _line_starts(text: str) -> list[int]:
    starts = [0]
    pos = 0
    while True:
        idx = text.find("\n", pos)
        if idx < 0:
            break
        starts.append(idx + 1)
        pos = idx + 1
    return starts


def _scan_markdown_for_metadata(
    text: str,
    *,
    line_offset: int = 0,
    report_label: str = "<markdown>",
) -> tuple[list[_CiteSpan], list[tuple[int, int, str]], list[tuple[int, str]], list[dict[str, Any]]]:
    """Scan unfenced, non-inline-code Markdown blocks in linear time.

    Returns ``(cite_spans, prose_segments, table_rows, structural_contradictions)``
    where ``prose_segments`` are ``(start_offset, line_1based, masked_block_text)``
    and ``table_rows`` are ``(line_1based, masked_pipe_joined_row)`` for GFM table
    rows, with inline code spans and ``<!-- cite:... -->...<!-- /cite -->`` spans
    blanked out with spaces so accession/citation checks never fire inside code
    or double-fire on explicit cite spans.
    """
    lines_keep = text.splitlines(keepends=True)
    bare_lines = [ln.rstrip("\r\n") for ln in lines_keep]
    unclosed = fences.unclosed_fence_line(bare_lines)
    if unclosed is not None:
        if _RAW_CITE_HINT_RE.search(text) or _PUBLIC_STUDY_ACCESSION_RE.search(text):
            ln_no = unclosed + line_offset
            return (
                [],
                [],
                [],
                [
                    _issue(
                        "contradiction",
                        "metadata_md_unclosed_fence",
                        f"{report_label}:L{ln_no}",
                        f"line {ln_no}: unclosed fenced code block prevents reliable metadata/citation scanning",
                        report=report_label,
                        line=ln_no,
                    )
                ],
            )
        return [], [], [], []

    tagged = list(fences.mark_fenced(bare_lines))
    table_flags = fences._gfm_table_line_flags(bare_lines, tagged)
    starts = _line_starts(text)
    blocks = fences.split_unfenced_blocks(lines_keep, tagged)
    n_blocks = len(blocks)
    next_fence_char: list[int] = [len(text)] * n_blocks
    cur_fence = len(text)
    for b_idx in range(n_blocks - 1, -1, -1):
        next_fence_char[b_idx] = cur_fence
        if blocks[b_idx][2]:
            cur_fence = blocks[b_idx][0]

    close_positions: list[int] = []
    cp = 0
    while True:
        c_idx = text.find("-->", cp)
        if c_idx < 0:
            break
        close_positions.append(c_idx)
        cp = c_idx + 3

    cite_spans: list[_CiteSpan] = []
    prose_segments: list[tuple[int, int, str]] = []
    table_cells_by_line: dict[int, list[str]] = {}
    findings: list[dict[str, Any]] = []
    comment_skip_until = 0
    n_lines = len(starts)
    line_ptr = 0

    for b_idx, (b_start, b_end, _fence_before) in enumerate(blocks):
        if b_end <= comment_skip_until:
            continue
        scan_start = max(b_start, comment_skip_until)
        while line_ptr + 1 < n_lines and starts[line_ptr + 1] <= scan_start:
            line_ptr += 1
        raw_line_idx = line_ptr
        block_line = raw_line_idx + 1 + line_offset
        block_chars = list(text[scan_start:b_end])

        def _mask_range(abs_s: int, abs_e: int) -> None:
            rel_s = max(0, abs_s - scan_start)
            rel_e = min(len(block_chars), abs_e - scan_start)
            for k in range(rel_s, rel_e):
                if block_chars[k] != "\n":
                    block_chars[k] = " "

        runs, runs_by_len, cursors = fences.index_backtick_runs(text, scan_start, b_end)
        run_ptr = 0
        n_runs = len(runs)
        open_cite: tuple[str, int, int, int] | None = None  # (target, open_start, open_end, line)
        i = scan_start
        while i < b_end:
            while line_ptr + 1 < n_lines and starts[line_ptr + 1] <= i:
                line_ptr += 1
            ch = text[i]
            if ch == "\\" and i + 1 < b_end and text[i + 1] in ("\\", "`"):
                i += 2
                continue
            if ch == "`":
                while run_ptr < n_runs and runs[run_ptr][0] < i:
                    run_ptr += 1
                if run_ptr < n_runs and runs[run_ptr][0] == i:
                    r_start, r_end = runs[run_ptr]
                    r_len = r_end - r_start
                    idxs = runs_by_len[r_len]
                    c = cursors[r_len]
                    while c < len(idxs) and idxs[c] <= run_ptr:
                        c += 1
                    cursors[r_len] = c
                    if c < len(idxs):
                        close_r = runs[idxs[c]]
                        cursors[r_len] = c + 1
                        _mask_range(r_start, close_r[1])
                        i = close_r[1]
                    else:
                        i = r_end
                    continue
                i += 1
                continue
            if ch == "<" and text.startswith("<!--", i):
                if text.startswith("<!-->", i):
                    _mask_range(i, i + 5)
                    i += 5
                    continue
                if text.startswith("<!--->", i):
                    _mask_range(i, i + 6)
                    i += 6
                    continue
                pos_idx = bisect.bisect_left(close_positions, i + 4)
                close_pos = close_positions[pos_idx] if pos_idx < len(close_positions) else -1
                close_idx = close_pos if (close_pos >= 0 and close_pos + 3 <= b_end) else -1
                ln_no = line_ptr + 1 + line_offset
                if close_idx < 0:
                    is_block_html = fences.is_type2_html_comment_start(text, starts[line_ptr], i)
                    limit = next_fence_char[b_idx]
                    far_close = (
                        close_pos
                        if (is_block_html and close_pos >= 0 and close_pos + 3 <= limit)
                        else -1
                    )
                    head_slice = text[i + 4 : min(far_close if far_close >= 0 else b_end, i + 80)]
                    head_low = head_slice.strip().split(None, 1)[0].lower() if head_slice.strip() else ""
                    if head_low.startswith(("cite:", "/cite")):
                        findings.append(
                            _issue(
                                "contradiction",
                                "metadata_cite_malformed_tag",
                                f"{report_label}:L{ln_no}",
                                f"line {ln_no}: malformed or unterminated <!-- cite: --> marker",
                                report=report_label,
                                line=ln_no,
                            )
                        )
                    if far_close >= 0:
                        _mask_range(i, b_end)
                        comment_skip_until = far_close + 3
                        i = b_end
                        break
                    if is_block_html and not head_low.startswith(("cite:", "/cite")):
                        _mask_range(i, b_end)
                        comment_skip_until = limit
                        i = b_end
                        break
                    i += 4
                    continue

                raw_body = text[i + 4 : close_idx]
                stripped = raw_body.strip()
                head = stripped.split(None, 1)[0] if stripped else ""
                head_l = head.lower()
                is_cite_open = head_l.startswith("cite:")
                is_cite_close = head_l == "/cite" or head_l.startswith("/cite:")

                if is_cite_open:
                    if open_cite is not None:
                        findings.append(
                            _issue(
                                "contradiction",
                                "metadata_cite_malformed_tag",
                                f"{report_label}:L{ln_no}",
                                f"line {ln_no}: nested <!-- cite: --> marker opened before closing previous cite:{open_cite[0]}",
                                report=report_label,
                                line=ln_no,
                            )
                        )
                        open_cite = None
                    if "--" in raw_body or not stripped.startswith("cite:") or len(stripped.split()) != 1:
                        findings.append(
                            _issue(
                                "contradiction",
                                "metadata_cite_malformed_tag",
                                f"{report_label}:L{ln_no}",
                                f"line {ln_no}: invalid <!-- cite: --> directive ({_safe_utf8_diag(stripped)})",
                                report=report_label,
                                line=ln_no,
                            )
                        )
                    else:
                        target = stripped[len("cite:") :]
                        if not target:
                            findings.append(
                                _issue(
                                    "contradiction",
                                    "metadata_cite_malformed_tag",
                                    f"{report_label}:L{ln_no}",
                                    f"line {ln_no}: missing target after 'cite:'",
                                    report=report_label,
                                    line=ln_no,
                                )
                            )
                        else:
                            open_cite = (target, i, close_idx + 3, ln_no)
                    _mask_range(i, close_idx + 3)
                elif is_cite_close:
                    if "--" in raw_body or stripped != "/cite":
                        findings.append(
                            _issue(
                                "contradiction",
                                "metadata_cite_malformed_tag",
                                f"{report_label}:L{ln_no}",
                                f"line {ln_no}: malformed closing marker (expected '<!-- /cite -->')",
                                report=report_label,
                                line=ln_no,
                            )
                        )
                        open_cite = None
                    elif open_cite is None:
                        findings.append(
                            _issue(
                                "contradiction",
                                "metadata_cite_malformed_tag",
                                f"{report_label}:L{ln_no}",
                                f"line {ln_no}: stray closing <!-- /cite --> with no matching opening marker",
                                report=report_label,
                                line=ln_no,
                            )
                        )
                    else:
                        c_target, c_start, c_body_start, c_line = open_cite
                        cite_spans.append(
                            _CiteSpan(
                                target=c_target,
                                snapshot=text[c_body_start:i],
                                start=c_start,
                                end=close_idx + 3,
                                line=c_line,
                            )
                        )
                        _mask_range(c_start, close_idx + 3)
                        open_cite = None
                else:
                    _mask_range(i, close_idx + 3)
                i = close_idx + 3
                continue
            i += 1

        if open_cite is not None:
            c_target, c_start, _c_body_start, c_line = open_cite
            findings.append(
                _issue(
                    "contradiction",
                    "metadata_cite_malformed_tag",
                    f"{report_label}:L{c_line}",
                    f"line {c_line}: unclosed <!-- cite:{c_target} --> marker",
                    report=report_label,
                    line=c_line,
                )
            )
            _mask_range(c_start, b_end)

        masked_text = "".join(block_chars)
        if 0 <= raw_line_idx < len(table_flags) and table_flags[raw_line_idx]:
            cell = masked_text.rstrip("\r\n")
            if cell.strip():
                table_cells_by_line.setdefault(block_line, []).append(cell)
        else:
            prose_segments.append((scan_start, block_line, masked_text))

    table_rows: list[tuple[int, str]] = []
    for row_ln in sorted(table_cells_by_line):
        cells = table_cells_by_line[row_ln]
        if all(re.fullmatch(r"\s*:?-{1,}:?\s*", c) for c in cells):
            continue
        table_rows.append((row_ln, " | ".join(cells)))

    return cite_spans, prose_segments, table_rows, findings


# ---------------------------------------------------------------------------
# Deterministic citation checking against validated DatasetSourceRecord
# ---------------------------------------------------------------------------


_METHOD_INTRO_RE = re.compile(
    r"(?<![A-Za-z])(?:normalized|processed|preprocessed|filtered|aligned|integrated|clustered|"
    r"corrected|scored|imputed|analyzed|mapped|removed|annotated|batch-corrected)"
    r"(?:\s+[A-Za-z0-9_.-]+){0,3}\s+(?:using|via|with|by)\s+[A-Za-z0-9_.-]+\s*\Z",
    re.IGNORECASE,
)


def _strip_method_citation_spans(
    text: str,
    *,
    keep_accessions: tuple[str, ...] = (),
) -> str:
    """Mask parenthetical method citations (e.g. ``normalized with Harmony (Korsunsky et al., 2019, doi:...)``)
    so unrelated tool citations and their DOIs/PMIDs are not misattributed to a dataset.

    Never strips a parenthetical that mentions any accession in ``keep_accessions``.
    """
    if "(" not in text:
        return text
    spans, _cbo, _obc = _index_bracket_spans(text)
    if not spans:
        return text
    keep_norms = {_norm_acc(a) for a in keep_accessions if a}
    chars = list(text)
    for open_idx, close_excl in spans:
        if text[open_idx] != "(":
            continue
        prefix = text[max(0, open_idx - 100) : open_idx]
        if not _METHOD_INTRO_RE.search(prefix):
            continue
        inner = text[open_idx + 1 : close_excl - 1]
        if keep_norms:
            inner_up = inner.upper()
            if any(k in inner_up for k in keep_norms):
                continue
        for k in range(open_idx, close_excl):
            if chars[k] != "\n":
                chars[k] = " "
    return "".join(chars)


def _extract_attributions(snippet: str) -> list[tuple[str, int | None]]:
    """Extract explicit ``<Surname> et al. [YYYY]``, ``<A> & <B> YYYY``, or unambiguous ``<Surname>, YYYY`` attributions."""
    raw_found: list[tuple[int, str, int | None]] = []
    seen_spans: list[tuple[int, int]] = []
    for m in _ET_AL_RE.finditer(snippet):
        author = m.group(1).strip()
        year = int(m.group(2)) if m.group(2) else None
        raw_found.append((m.start(), author, year))
        seen_spans.append((m.start(), m.end()))
    for m in _TWO_AUTHOR_RE.finditer(snippet):
        if any(s <= m.start() < e for s, e in seen_spans):
            continue
        author = m.group(1).strip()
        year = int(m.group(2)) if m.group(2) else None
        raw_found.append((m.start(), author, year))
        seen_spans.append((m.start(), m.end()))
    # Only extract single-author `(Surname, YYYY)` / `Surname (YYYY)` when no `et al.` /
    # two-author attribution is already present (prevents false positives on `Zheng et al., Nature, 2024`).
    if not raw_found:
        for m in _SINGLE_AUTHOR_YEAR_RE.finditer(snippet):
            author = m.group(1).strip()
            if _norm_author(author) in _NON_AUTHOR_WORDS:
                continue
            year = int(m.group(2))
            raw_found.append((m.start(), author, year))
    raw_found.sort(key=lambda item: item[0])
    return [(auth, yr) for _pos, auth, yr in raw_found]


def _check_snippet_against_source(
    snippet: str,
    src: DatasetSourceRecord,
    *,
    target_label: str,
    require_citation_present: bool = False,
    allow_other_registered_authors: set[str] | None = None,
    strip_method_citations: bool = False,
    extra: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compare explicit author/year/DOI/PMID tokens in ``snippet`` against ``src``.

    Returns ``(contradictions, unverified)``. Never certifies bibliographic claims
    when ``src.citation`` (or a cited DOI/PMID field) lacks canonical evidence.
    """
    contras: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    cit = src.citation
    extra_kw = dict(extra or {})

    eval_snippet = (
        _strip_method_citation_spans(snippet, keep_accessions=src.all_accessions)
        if strip_method_citations
        else snippet
    )

    attributions = _extract_attributions(eval_snippet)
    inline_dois = [
        _norm_doi(_clean_trailing_doi_punct(m.group(1)))
        for m in _INLINE_DOI_RE.finditer(eval_snippet)
    ]
    inline_dois = [d for d in inline_dois if d]
    inline_pmids = [m.group(1) for m in _INLINE_PMID_RE.finditer(eval_snippet)]

    if cit is None:
        # Accession-only sidecars are valid for metadata_overrides, but cannot certify
        # explicit <!-- cite:... --> spans or bibliographic attributions/DOIs/PMIDs.
        if require_citation_present or attributions or inline_dois or inline_pmids:
            unverified.append(
                _issue(
                    "unverified",
                    "metadata_citation_unverified_source",
                    target_label,
                    (
                        f"{target_label}: cites bibliographic metadata for {src.accession}, "
                        f"but {src.path} has no 'citation' block"
                    ),
                    accession=src.accession,
                    source_file=src.path,
                    **extra_kw,
                )
            )
    else:
        exp_author = cit["first_author"]
        exp_author_norm = _norm_author(exp_author)
        exp_year = cit["year"]
        exp_doi_norm = _norm_doi(cit["doi"]) if cit.get("doi") else None
        exp_pmid = cit.get("pmid")

        other_ok = allow_other_registered_authors or set()
        has_expected_author = bool(
            re.search(
                r"(?<![A-Za-z])" + re.escape(exp_author_norm) + r"(?![A-Za-z])",
                _norm_author(eval_snippet),
            )
        )

        for auth, yr in attributions:
            auth_norm = _norm_author(auth)
            if auth_norm != exp_author_norm:
                if auth_norm in other_ok:
                    continue
                contras.append(
                    _issue(
                        "contradiction",
                        "metadata_citation_author_mismatch",
                        target_label,
                        (
                            f"{target_label}: cites {auth!r} for {src.accession}, "
                            f"but {src.path} records first_author {exp_author!r}"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        cited_author=auth,
                        expected_author=exp_author,
                        **extra_kw,
                    )
                )
            elif yr is not None and yr != exp_year:
                contras.append(
                    _issue(
                        "contradiction",
                        "metadata_citation_year_mismatch",
                        target_label,
                        (
                            f"{target_label}: cites year {yr} for {src.accession} ({exp_author}), "
                            f"but {src.path} records year {exp_year}"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        cited_year=yr,
                        expected_year=exp_year,
                        **extra_kw,
                    )
                )

        # Also check single-author `<expected_author> (YYYY)` / `<expected_author>, YYYY` year mismatches.
        if has_expected_author and not any(
            c["code"] == "metadata_citation_year_mismatch" for c in contras
        ):
            m_single_yr = re.search(
                r"(?<![A-Za-z])"
                + re.escape(exp_author_norm)
                + r"[\s,;]*\(?((?:19|20)[0-9]{2})\)?",
                _norm_author(eval_snippet),
            )
            if m_single_yr:
                single_yr = int(m_single_yr.group(1))
                if single_yr != exp_year:
                    contras.append(
                        _issue(
                            "contradiction",
                            "metadata_citation_year_mismatch",
                            target_label,
                            (
                                f"{target_label}: cites year {single_yr} for {src.accession} "
                                f"({exp_author}), but {src.path} records year {exp_year}"
                            ),
                            accession=src.accession,
                            source_file=src.path,
                            cited_year=single_yr,
                            expected_year=exp_year,
                            **extra_kw,
                        )
                    )

        if require_citation_present:
            if not has_expected_author and not any(
                c["code"] == "metadata_citation_author_mismatch" for c in contras
            ):
                contras.append(
                    _issue(
                        "contradiction",
                        "metadata_citation_author_mismatch",
                        target_label,
                        (
                            f"{target_label}: cite span for {src.accession} does not name "
                            f"expected first_author {exp_author!r} (from {src.path})"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        expected_author=exp_author,
                        **extra_kw,
                    )
                )
            years_in_span = [int(m.group(1)) for m in _YEAR_RE.finditer(eval_snippet)]
            if years_in_span and exp_year not in years_in_span and not any(
                c["code"] == "metadata_citation_year_mismatch" for c in contras
            ):
                contras.append(
                    _issue(
                        "contradiction",
                        "metadata_citation_year_mismatch",
                        target_label,
                        (
                            f"{target_label}: cite span for {src.accession} states year(s) "
                            f"{years_in_span}, but {src.path} records {exp_year}"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        expected_year=exp_year,
                        **extra_kw,
                    )
                )

        # Cross-check explicit DOIs and PMIDs; emit `unverified` if sidecar lacks canonical value.
        for found_doi in inline_dois:
            if exp_doi_norm is None:
                unverified.append(
                    _issue(
                        "unverified",
                        "metadata_citation_unverified_source",
                        target_label,
                        (
                            f"{target_label}: cites DOI {found_doi!r} for {src.accession}, "
                            f"but {src.path} records no 'citation.doi'"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        **extra_kw,
                    )
                )
            elif found_doi != exp_doi_norm:
                contras.append(
                    _issue(
                        "contradiction",
                        "metadata_citation_id_mismatch",
                        target_label,
                        (
                            f"{target_label}: cites DOI {found_doi!r} for {src.accession}, "
                            f"but {src.path} records DOI {cit['doi']!r}"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        **extra_kw,
                    )
                )
        for found_pmid in inline_pmids:
            if exp_pmid is None:
                unverified.append(
                    _issue(
                        "unverified",
                        "metadata_citation_unverified_source",
                        target_label,
                        (
                            f"{target_label}: cites PMID {found_pmid!r} for {src.accession}, "
                            f"but {src.path} records no 'citation.pmid'"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        **extra_kw,
                    )
                )
            elif found_pmid != exp_pmid:
                contras.append(
                    _issue(
                        "contradiction",
                        "metadata_citation_id_mismatch",
                        target_label,
                        (
                            f"{target_label}: cites PMID {found_pmid!r} for {src.accession}, "
                            f"but {src.path} records PMID {exp_pmid!r}"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        **extra_kw,
                    )
                )

    if require_citation_present:
        # In an explicit <!-- cite:target --> span, any public accession mentioned must belong to `src`.
        allowed_accs = {_norm_acc(a) for a in src.all_accessions}
        for m in _PUBLIC_STUDY_ACCESSION_RE.finditer(eval_snippet):
            tok = m.group(1)
            if _norm_acc(tok) not in allowed_accs:
                contras.append(
                    _issue(
                        "contradiction",
                        "metadata_citation_id_mismatch",
                        target_label,
                        (
                            f"{target_label}: cite span mentions accession {tok!r}, "
                            f"which does not belong to {src.accession} ({src.path})"
                        ),
                        accession=src.accession,
                        source_file=src.path,
                        **extra_kw,
                    )
                )

    return contras, unverified


def _build_registered_accession_regex(catalog: _SourceCatalog) -> re.Pattern[str] | None:
    if not catalog.by_accession:
        return None
    # Sort longest first so longer prefixes match before shorter substrings.
    accs = sorted(
        {a for rec in catalog.records for a in rec.all_accessions},
        key=lambda s: (-len(s), s),
    )
    pattern = r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(a) for a in accs) + r")(?![A-Za-z0-9_])"
    return re.compile(pattern, re.IGNORECASE)


def _index_bracket_spans(
    text: str,
) -> tuple[list[tuple[int, int]], dict[int, int], dict[int, int]]:
    """Index all matched ``(...)`` and ``[...]`` spans in a single O(N) pass.

    Returns ``(sorted_spans, close_by_open, open_by_close)`` where ``sorted_spans`` are
    ``(open_idx, close_idx_excl)`` sorted outermost-first by ``(open_idx, -close_idx_excl)``.
    """
    pairs = {")": "(", "]": "["}
    opens = {"(", "["}
    stack: list[tuple[str, int]] = []
    spans: list[tuple[int, int]] = []
    close_by_open: dict[int, int] = {}
    open_by_close: dict[int, int] = {}
    for i, ch in enumerate(text):
        if ch in opens:
            stack.append((ch, i))
        elif ch in pairs and stack and stack[-1][0] == pairs[ch]:
            _, open_idx = stack.pop()
            end_excl = i + 1
            spans.append((open_idx, end_excl))
            close_by_open[open_idx] = end_excl
            open_by_close[end_excl] = open_idx
    spans.sort(key=lambda pair: (pair[0], -pair[1]))
    return spans, close_by_open, open_by_close


def _extract_paired_context_for_accession(
    block_text: str,
    unit_start: int,
    unit_end: int,
    my_norm: str,
    enc: tuple[int, int] | None,
    enc_has_other: bool,
    close_by_open: dict[int, int],
    acc_matches: list[tuple[int, int, str]],
    acc_starts: list[int],
    catalog: _SourceCatalog,
    *,
    prev_claimed_end: int = 0,
    next_acc_start: int | None = None,
    include_unit_body: bool = False,
) -> tuple[str, set[str], int]:
    """Return ``(direct_paired_snippet, other_registered_authors, claimed_end)`` in O(1) amortized time.

    Enforces strict adjacency boundaries (``prev_claimed_end`` and ``next_acc_start``) so
    adjacent citations such as ``GSE223003 (Zheng et al., 2024), GSE140802 (Weinreb et al., 2020)``
    never borrow each other's authors, DOIs, or PMIDs.
    """
    snippets: list[str] = []
    scan_ranges: list[tuple[int, int]] = []
    claimed_end = unit_end
    n_text = len(block_text)
    next_limit = next_acc_start if next_acc_start is not None else n_text

    if enc is not None:
        es, ee = enc
        claimed_end = max(claimed_end, ee)
        if not enc_has_other:
            lead_start_lim = max(0, es - 120, prev_claimed_end)
            lead_window = block_text[lead_start_lim:es]
            m_lead = _LEAD_ADJ_RE.search(lead_window)
            if m_lead:
                span_s = es - len(m_lead.group(0))
                snippets.append(block_text[span_s:ee])
                scan_ranges.append((span_s, ee))
            else:
                snippets.append(block_text[es + 1 : ee - 1])
                scan_ranges.append((es + 1, ee - 1))
        else:
            semi_before = block_text.rfind(";", es + 1, unit_start)
            semi_after = block_text.find(";", unit_end, ee - 1)
            sub_s = semi_before + 1 if semi_before >= 0 else es + 1
            sub_e = semi_after if semi_after >= 0 else ee - 1
            sub_lo = bisect.bisect_left(acc_starts, sub_s)
            sub_hi = bisect.bisect_left(acc_starts, sub_e)
            sub_has_other = any(acc_matches[k][2] != my_norm for k in range(sub_lo, sub_hi))
            if sub_has_other and (sub_e - sub_s) > 240:
                sub_s = max(sub_s, unit_start - 120)
                sub_e = min(sub_e, unit_end + 120)
            snippets.append(block_text[sub_s:sub_e])
            scan_ranges.append((sub_s, sub_e))
    else:
        lead_start_lim = max(0, unit_start - 120, prev_claimed_end)
        lead_window = block_text[lead_start_lim:unit_start]
        m_lead = _LEAD_ADJ_RE.search(lead_window)
        if m_lead:
            span_s = unit_start - len(m_lead.group(0))
            snippets.append(block_text[span_s:unit_end])
            scan_ranges.append((span_s, unit_end))
        elif include_unit_body:
            snippets.append(block_text[unit_start:unit_end])
            scan_ranges.append((unit_start, unit_end))

        # Check balanced trailing `(...)` / `[...]` directly after unit (not crossing next accession).
        ws_pos = unit_end
        while ws_pos < next_limit and block_text[ws_pos] in (" ", "\t"):
            ws_pos += 1
        trail_after = unit_end
        if ws_pos in close_by_open:
            paren_end = close_by_open[ws_pos]
            if paren_end <= next_limit and (paren_end - ws_pos) <= 240:
                snippets.append(block_text[ws_pos:paren_end])
                scan_ranges.append((ws_pos, paren_end))
                trail_after = paren_end
                claimed_end = max(claimed_end, paren_end)

        trail_lim = min(next_limit, trail_after + 160)
        trail_window = block_text[trail_after:trail_lim]
        m_trail_direct = _TRAIL_ADJ_RE.match(trail_window)
        if m_trail_direct:
            t_end = trail_after + m_trail_direct.end()
            # Guard against stealing a leading attribution that immediately introduces a
            # *different* accession (e.g. `GSE223003, Weinreb et al. (2020) (GSE140802)`).
            after_t = t_end
            while after_t < n_text and block_text[after_t] in (" ", "\t"):
                after_t += 1
            steals_next = False
            if next_acc_start is not None and after_t == next_acc_start:
                steals_next = True
            elif after_t in close_by_open:
                nxt_p_end = close_by_open[after_t]
                lo_n = bisect.bisect_left(acc_starts, after_t + 1)
                hi_n = bisect.bisect_left(acc_starts, nxt_p_end)
                if any(acc_matches[k][2] != my_norm for k in range(lo_n, hi_n)):
                    steals_next = True
            if not steals_next:
                snippets.append(block_text[trail_after:t_end])
                scan_ranges.append((trail_after, t_end))
                claimed_end = max(claimed_end, t_end)

    combined = " ; ".join(snippets)
    other_authors: set[str] = set()
    for rs, re_pos in scan_ranges:
        lo = bisect.bisect_left(acc_starts, rs)
        hi = bisect.bisect_left(acc_starts, re_pos)
        for k in range(lo, hi):
            other_norm = acc_matches[k][2]
            if other_norm == my_norm:
                continue
            other_rec = catalog.by_accession.get(other_norm)
            if other_rec is not None and other_rec.citation is not None:
                other_authors.add(_norm_author(other_rec.citation["first_author"]))
    return combined, other_authors, claimed_end


def _check_accession_pairings_in_chunk(
    chunk_text: str,
    catalog: _SourceCatalog,
    reg_acc_re: re.Pattern[str] | None,
    *,
    target_label_fn: Any,
    extra_fn: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, set[str]]:
    """Shared strictly-O(N) accession-paired citation checker for Markdown prose and DataAsset fields."""
    contras: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    matched_accs: set[str] = set()
    checked = 0
    if reg_acc_re is None or not chunk_text.strip():
        return contras, unverified, checked, matched_accs

    acc_matches: list[tuple[int, int, str]] = [
        (m.start(), m.end(), _norm_acc(m.group(1)))
        for m in reg_acc_re.finditer(chunk_text)
    ]
    if not acc_matches:
        return contras, unverified, checked, matched_accs

    acc_starts = [m[0] for m in acc_matches]
    bracket_spans, close_by_open, open_by_close = _index_bracket_spans(chunk_text)
    b_idx = 0
    n_b = len(bracket_spans)
    active_brackets: list[tuple[int, int]] = []

    # O(1)-cached span classifications so repeated accessions inside one group never rescan O(N^2).
    enc_classification_cache: dict[tuple[int, int], bool] = {}
    seen_single_enc: set[tuple[int, int, str]] = set()
    seen_link_units: set[tuple[int, int, str]] = set()
    prev_claimed_end = 0
    n_matches = len(acc_matches)

    def _span_has_other_acc(span: tuple[int, int], my_norm: str) -> bool:
        cached = enc_classification_cache.get(span)
        if cached is not None:
            return cached
        lo = bisect.bisect_left(acc_starts, span[0] + 1)
        hi = bisect.bisect_left(acc_starts, span[1] - 1)
        has_multi = any(acc_matches[k][2] != my_norm for k in range(lo, hi))
        enc_classification_cache[span] = has_multi
        return has_multi

    for m_idx, (a_start, a_end, a_norm) in enumerate(acc_matches):
        rec = catalog.by_accession.get(a_norm)
        if rec is None:
            continue
        matched_accs.add(_norm_acc(rec.accession))

        # Advance O(N) bracket sweep to maintain all matched spans enclosing [a_start, a_end).
        while b_idx < n_b and bracket_spans[b_idx][0] < a_start:
            bs, be = bracket_spans[b_idx]
            while active_brackets and active_brackets[-1][1] <= bs:
                active_brackets.pop()
            active_brackets.append((bs, be))
            b_idx += 1
        while active_brackets and active_brackets[-1][1] <= a_start:
            active_brackets.pop()

        enc: tuple[int, int] | None = None
        enc_stack_idx = -1
        for k in range(len(active_brackets) - 1, -1, -1):
            if active_brackets[k][1] >= a_end:
                enc = active_brackets[k]
                enc_stack_idx = k
                break

        # Detect Markdown inline links `[label](url)` so the entire rendered link acts as
        # one accession-bearing unit when finding outer parens or adjacent citations.
        unit_start = a_start
        unit_end = a_end
        include_unit_body = False
        if enc is not None:
            es, ee = enc
            link_unit: tuple[int, int] | None = None
            if chunk_text[es] == "[" and ee in close_by_open and chunk_text[ee] == "(":
                link_unit = (es, close_by_open[ee])
            elif chunk_text[es] == "(" and es in open_by_close and chunk_text[open_by_close[es]] == "[":
                link_unit = (open_by_close[es], ee)
            if link_unit is not None:
                lkey = (link_unit[0], link_unit[1], rec.accession)
                if lkey in seen_link_units:
                    continue
                seen_link_units.add(lkey)
                unit_start, unit_end = link_unit
                include_unit_body = True
                # Climb out of the link brackets to any outer enclosing paren `(Dai et al., 2024; [GSE](url))`.
                outer_enc: tuple[int, int] | None = None
                for k in range(enc_stack_idx - 1, -1, -1):
                    if active_brackets[k][0] < unit_start and active_brackets[k][1] >= unit_end:
                        outer_enc = active_brackets[k]
                        break
                enc = outer_enc

        enc_has_other = False
        if enc is not None:
            enc_has_other = _span_has_other_acc(enc, a_norm)
            if not enc_has_other:
                dedup_key = (enc[0], enc[1], rec.accession)
                if dedup_key in seen_single_enc:
                    continue
                seen_single_enc.add(dedup_key)

        # Find the start of the next accession occurrence strictly after unit_end.
        next_acc_start: int | None = None
        nxt_idx = bisect.bisect_left(acc_starts, unit_end)
        if nxt_idx < n_matches:
            next_acc_start = acc_starts[nxt_idx]

        paired_snippet, other_authors, claimed_end = _extract_paired_context_for_accession(
            chunk_text,
            unit_start,
            unit_end,
            a_norm,
            enc,
            enc_has_other,
            close_by_open,
            acc_matches,
            acc_starts,
            catalog,
            prev_claimed_end=prev_claimed_end,
            next_acc_start=next_acc_start,
            include_unit_body=include_unit_body,
        )
        prev_claimed_end = max(prev_claimed_end, claimed_end)

        if paired_snippet.strip():
            checked += 1
            sc_c, sc_u = _check_snippet_against_source(
                paired_snippet,
                rec,
                target_label=target_label_fn(a_start, rec),
                require_citation_present=False,
                allow_other_registered_authors=other_authors,
                strip_method_citations=True,
                extra=extra_fn(a_start, rec),
            )
            contras.extend(sc_c)
            unverified.extend(sc_u)

    return contras, unverified, checked, matched_accs


def _check_markdown_text_against_catalog(
    text: str,
    catalog: _SourceCatalog,
    *,
    report_label: str,
    line_offset: int = 0,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    int,
    set[str],
    set[str],
    bool,
    bool,
]:
    """Run all 4 offline grounding rules on Markdown text in linear time.

    Returns ``(contradictions, unverified, checked_items, matched_accessions,
    matched_asset_ids, has_unresolved_reference, had_cite_marker)``.
    """
    cite_spans, prose_segments, table_rows, struct_contras = _scan_markdown_for_metadata(
        text, line_offset=line_offset, report_label=report_label
    )
    contradictions: list[dict[str, Any]] = list(struct_contras)
    unverified: list[dict[str, Any]] = []
    matched_accs: set[str] = set()
    matched_asset_ids: set[str] = set()
    has_unresolved_ref = False
    had_cite_marker = bool(cite_spans or struct_contras or _RAW_CITE_HINT_RE.search(text))
    checked_items = 0

    # Rule 1: Explicit <!-- cite:<target> -->...<!-- /cite --> spans
    for span in cite_spans:
        checked_items += 1
        label = f"{report_label}:L{span.line}#{span.target}"
        src = catalog.by_asset_id.get(span.target)
        if src is not None:
            matched_asset_ids.add(span.target)
        else:
            src = catalog.by_accession.get(_norm_acc(span.target))
        if src is None:
            if (
                span.target in catalog.explicit_asset_to_path
                or f"data_asset:{span.target}" in catalog.path_contradictions
                or span.target in catalog.conflicts_by_asset_id
                or span.target in catalog.broken_paths_by_asset_id
            ):
                matched_asset_ids.add(span.target)
                continue
            if _norm_acc(span.target) in catalog.broken_paths_by_accession:
                matched_accs.add(_norm_acc(span.target))
                continue
            has_unresolved_ref = True
            unverified.append(
                _issue(
                    "unverified",
                    "metadata_cite_unknown_target",
                    label,
                    f"line {span.line}: <!-- cite:{span.target} --> does not match any data/metadata/*/source.json",
                    report=report_label,
                    line=span.line,
                    cite_target=span.target,
                )
            )
            continue
        matched_accs.add(_norm_acc(src.accession))
        sc_c, sc_u = _check_snippet_against_source(
            span.snapshot,
            src,
            target_label=label,
            require_citation_present=True,
            extra={"report": report_label, "line": span.line},
        )
        contradictions.extend(sc_c)
        unverified.extend(sc_u)

    reg_acc_re = _build_registered_accession_regex(catalog)

    def _scan_unregistered_study_accessions(
        seg_text: str, seg_line: int, line_starts: list[int]
    ) -> None:
        nonlocal has_unresolved_ref
        for m_pub in _PUBLIC_STUDY_ACCESSION_RE.finditer(seg_text):
            tok = m_pub.group(1)
            ntok = _norm_acc(tok)
            if ntok not in catalog.by_accession:
                if ntok in catalog.broken_paths_by_accession:
                    matched_accs.add(ntok)
                    continue
                has_unresolved_ref = True
                ln_no = seg_line + bisect.bisect_right(line_starts, m_pub.start()) - 1
                unverified.append(
                    _issue(
                        "unverified",
                        "metadata_accession_unregistered",
                        f"{report_label}:L{ln_no}#{tok}",
                        (
                            f"line {ln_no}: study accession {tok!r} is not registered in any "
                            "data/metadata/*/source.json"
                        ),
                        report=report_label,
                        line=ln_no,
                        accession=tok,
                    )
                )

    def _check_local_pairings(
        chunk_text: str, chunk_start_ln: int, line_starts: list[int]
    ) -> None:
        nonlocal checked_items

        def _ln(pos: int) -> int:
            return chunk_start_ln + bisect.bisect_right(line_starts, pos) - 1

        pc, pu, pchk, paccs = _check_accession_pairings_in_chunk(
            chunk_text,
            catalog,
            reg_acc_re,
            target_label_fn=lambda pos, rec: f"{report_label}:L{_ln(pos)}#{rec.accession}",
            extra_fn=lambda pos, _rec: {"report": report_label, "line": _ln(pos)},
        )
        contradictions.extend(pc)
        unverified.extend(pu)
        checked_items += pchk
        matched_accs.update(paccs)

    # Rule 3 & Rule 4 on non-table prose blocks
    for _seg_start, seg_line, seg_text in prose_segments:
        l_starts = _line_starts(seg_text)
        _scan_unregistered_study_accessions(seg_text, seg_line, l_starts)
        _check_local_pairings(seg_text, seg_line, l_starts)

    # Rule 3 & Rule 4 on GFM table rows (single-accession rows pair every cell in the row)
    for row_ln, row_text in table_rows:
        row_starts = [0]
        _scan_unregistered_study_accessions(row_text, row_ln, row_starts)
        if reg_acc_re is None:
            continue
        unique_recs: dict[str, DatasetSourceRecord] = {}
        for m_acc in reg_acc_re.finditer(row_text):
            rec = catalog.by_accession.get(_norm_acc(m_acc.group(1)))
            if rec is not None:
                unique_recs[rec.accession] = rec
                matched_accs.add(_norm_acc(rec.accession))
        if len(unique_recs) == 1:
            rec = next(iter(unique_recs.values()))
            checked_items += 1
            sc_c, sc_u = _check_snippet_against_source(
                row_text,
                rec,
                target_label=f"{report_label}:L{row_ln}#{rec.accession}",
                require_citation_present=False,
                strip_method_citations=True,
                extra={"report": report_label, "line": row_ln},
            )
            contradictions.extend(sc_c)
            unverified.extend(sc_u)
        elif len(unique_recs) > 1:
            _check_local_pairings(row_text, row_ln, row_starts)

    return (
        contradictions,
        unverified,
        checked_items,
        matched_accs,
        matched_asset_ids,
        has_unresolved_ref,
        had_cite_marker,
    )


# ---------------------------------------------------------------------------
# Claim-level verification & plan-review override surfacing
# ---------------------------------------------------------------------------


def _dedup_issues(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in items:
        key = (
            str(item.get("verdict")),
            str(item.get("code")),
            str(item.get("target")),
            str(item.get("message")),
        )
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _evaluate_claim_metadata(
    claim: Any,
    ledger: Any,
    *,
    repo_root: Path,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
    _catalog: _SourceCatalog | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Claim-scoped offline verification & evidence-file discovery shared by DAG eval and verifier."""
    if not _claim_has_metadata_scope(claim):
        return [], {}, [], []

    # Load all ledger explicit source_file mappings so <!-- cite:<asset_id> --> can resolve
    # accession-only sidecars via DataAsset.source_file, then scope hashes & issues strictly
    # to the records actually referenced by this claim.
    if _catalog is not None:
        catalog = _catalog
    else:
        all_explicit_sfs = _explicit_source_files_for_ledger(ledger, claim=None)
        catalog = _load_source_catalog(
            repo_root,
            explicit_source_files=all_explicit_sfs,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )

    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    relevant_paths: set[str] = set()
    matched_recs: dict[str, DatasetSourceRecord] = {}
    checked_items = 0
    has_unresolved_ref = False
    claim_had_activity = False
    claim_had_cite_marker = False
    emitted_asset_ids: set[str] = set()
    emitted_accs: set[str] = set()

    def _mark_record_relevant(rec: DatasetSourceRecord) -> None:
        relevant_paths.add(rec.path)
        matched_recs[rec.accession] = rec
        if rec.asset_id is not None and rec.asset_id not in emitted_asset_ids:
            emitted_asset_ids.add(rec.asset_id)
            for sibling in catalog.records_by_asset_id.get(rec.asset_id, ()):
                relevant_paths.add(sibling.path)
            contradictions.extend(catalog.conflicts_by_asset_id.get(rec.asset_id, ()))
            for bpath in catalog.broken_paths_by_asset_id.get(rec.asset_id, ()):
                relevant_paths.add(bpath)
                contradictions.extend(catalog.path_contradictions.get(bpath, ()))
                unverified.extend(catalog.path_unverified.get(bpath, ()))
        for acc in rec.all_accessions:
            nacc = _norm_acc(acc)
            if nacc not in emitted_accs:
                emitted_accs.add(nacc)
                for sibling in catalog.records_by_accession.get(nacc, ()):
                    relevant_paths.add(sibling.path)
                contradictions.extend(catalog.conflicts_by_accession.get(nacc, ()))
                for bpath in catalog.broken_paths_by_accession.get(nacc, ()):
                    relevant_paths.add(bpath)
                    contradictions.extend(catalog.path_contradictions.get(bpath, ()))
                    unverified.extend(catalog.path_unverified.get(bpath, ()))

    def _mark_asset_id_relevant(aid: str) -> None:
        if f"data_asset:{aid}" in catalog.path_contradictions:
            contradictions.extend(catalog.path_contradictions[f"data_asset:{aid}"])
        norm_p = catalog.explicit_asset_to_path.get(aid)
        if norm_p is not None:
            relevant_paths.add(norm_p)
            contradictions.extend(catalog.path_contradictions.get(norm_p, ()))
            unverified.extend(catalog.path_unverified.get(norm_p, ()))
        if aid not in emitted_asset_ids:
            emitted_asset_ids.add(aid)
            for sibling in catalog.records_by_asset_id.get(aid, ()):
                relevant_paths.add(sibling.path)
            contradictions.extend(catalog.conflicts_by_asset_id.get(aid, ()))
            for bpath in catalog.broken_paths_by_asset_id.get(aid, ()):
                relevant_paths.add(bpath)
                contradictions.extend(catalog.path_contradictions.get(bpath, ()))
                unverified.extend(catalog.path_unverified.get(bpath, ()))
        rec = catalog.by_asset_id.get(aid)
        if rec is not None:
            _mark_record_relevant(rec)

    def _mark_accession_relevant(nacc: str) -> None:
        if nacc not in emitted_accs:
            emitted_accs.add(nacc)
            for sibling in catalog.records_by_accession.get(nacc, ()):
                relevant_paths.add(sibling.path)
            contradictions.extend(catalog.conflicts_by_accession.get(nacc, ()))
            for bpath in catalog.broken_paths_by_accession.get(nacc, ()):
                relevant_paths.add(bpath)
                contradictions.extend(catalog.path_contradictions.get(bpath, ()))
                unverified.extend(catalog.path_unverified.get(bpath, ()))
        rec = catalog.by_accession.get(nacc)
        if rec is not None:
            _mark_record_relevant(rec)

    # Read Markdown report text early if present so we can also detect explicit <!-- cite: -->
    # markers even when the repo has an unsafe symlinked data/ root.
    raw_report = getattr(claim, "report", None)
    norm_report: str | None = None
    report_text: str | None = None
    rep_err: str | None = None
    rep_detail: str | None = None
    if (
        isinstance(raw_report, str)
        and raw_report.strip()
        and Path(raw_report.strip()).suffix.lower() in (".md", ".markdown")
    ):
        norm_report = _normalize_repo_rel_posix(raw_report)
        if norm_report:
            report_text, _rep_sha, _rep_ident, _rep_parts, rep_err, rep_detail = cmr.read_contained_utf8(
                norm_report,
                repo_root,
                snapshot_registry=snapshot_registry,
                root_dev_ino=root_dev_ino,
            )

    # Silent no-op when the repository has no sidecars, no explicit source_file declarations,
    # and no incomplete/errored discovery scan — UNLESS this claim uses <!-- cite:... -->
    # while data/ or data/metadata/ is an unsafe symlink.
    if not catalog.has_any_source_config:
        if (
            catalog.discovery_root_unsafe
            and report_text is not None
            and _RAW_CITE_HINT_RE.search(report_text)
        ):
            root_contras = _dedup_issues(list(catalog.discovery_root_unsafe))
            binding_rec: dict[str, Any] = {
                "source_files": [],
                "matched_accessions": [],
                "checked_items": 0,
                "active_overrides": [],
                "status": "contradiction",
                "issues": root_contras,
            }
            return [binding_rec], {}, root_contras, []
        return [], {}, [], []

    # Preserve repository-level scan contradictions/unverified (e.g. root changed or scan cap >500).
    if catalog.discovery_scan_contradictions:
        contradictions.extend(catalog.discovery_scan_contradictions)
        claim_had_activity = True
    if catalog.discovery_scan_unverified:
        unverified.extend(catalog.discovery_scan_unverified)
        claim_had_activity = True

    # Rule 2: Ground claim's declared data_assets descriptions & caveats (separately & scoped)
    ledger_assets = getattr(ledger, "data_assets", None) or {}
    claim_asset_ids = list(getattr(claim, "data_assets", ()) or ())
    reg_acc_re = _build_registered_accession_regex(catalog)

    for aid in claim_asset_ids:
        asset = ledger_assets.get(aid)
        if asset is None:
            continue
        desc = str(getattr(asset, "description", "") or "")
        cav = str(getattr(asset, "caveat", "") or "")

        # Determine linked source.json record (or malformed sidecar matching asset_id) for this data_asset
        linked_src: DatasetSourceRecord | None = None
        has_explicit_sf = isinstance(getattr(asset, "source_file", None), str) and bool(
            str(getattr(asset, "source_file")).strip()
        )
        if (
            has_explicit_sf
            or aid in catalog.by_asset_id
            or aid in catalog.conflicts_by_asset_id
            or aid in catalog.broken_paths_by_asset_id
            or f"data_asset:{aid}" in catalog.path_contradictions
        ):
            _mark_asset_id_relevant(aid)
            claim_had_activity = True
            norm_sf = catalog.explicit_asset_to_path.get(aid)
            if norm_sf:
                linked_src = catalog.by_path.get(norm_sf)
            if linked_src is None:
                linked_src = catalog.by_asset_id.get(aid)

        if linked_src is None and reg_acc_re is not None and desc.strip():
            hits = [
                catalog.by_accession[_norm_acc(m.group(1))]
                for m in reg_acc_re.finditer(desc)
                if _norm_acc(m.group(1)) in catalog.by_accession
            ]
            unique_hits = {r.accession: r for r in hits}
            if len(unique_hits) == 1:
                linked_src = next(iter(unique_hits.values()))
                _mark_record_relevant(linked_src)
                claim_had_activity = True

        # Ground description (strip individual method-citation spans rather than skipping whole field)
        if desc.strip():
            if _RAW_CITE_HINT_RE.search(desc):
                claim_had_activity = True
                claim_had_cite_marker = True
                dc, du, dchk, daccs, daids, dunres, _ = _check_markdown_text_against_catalog(
                    desc, catalog, report_label=f"data_asset:{aid}"
                )
                contradictions.extend(dc)
                unverified.extend(du)
                checked_items += dchk
                if dunres:
                    has_unresolved_ref = True
                for nacc in daccs:
                    _mark_accession_relevant(nacc)
                for maid in daids:
                    _mark_asset_id_relevant(maid)
            elif reg_acc_re is not None and reg_acc_re.search(desc):
                claim_had_activity = True
                dc, du, dchk, daccs = _check_accession_pairings_in_chunk(
                    desc,
                    catalog,
                    reg_acc_re,
                    target_label_fn=lambda _pos, _rec, _aid=aid: f"data_asset:{_aid}",
                    extra_fn=lambda _pos, _rec, _aid=aid: {"asset_id": _aid},
                )
                contradictions.extend(dc)
                unverified.extend(du)
                checked_items += dchk
                for nacc in daccs:
                    _mark_accession_relevant(nacc)
            elif linked_src is not None:
                # Linked by source_file or asset_id without repeating the accession in description.
                # Exclude individual method citation spans (e.g. `normalized with Harmony (Korsunsky et al., 2019, doi:...)`)
                # and verify the remaining dataset attribution and identifiers.
                claim_had_activity = True
                checked_items += 1
                sc_c, sc_u = _check_snippet_against_source(
                    desc,
                    linked_src,
                    target_label=f"data_asset:{aid}",
                    require_citation_present=False,
                    strip_method_citations=True,
                    extra={"asset_id": aid},
                )
                contradictions.extend(sc_c)
                unverified.extend(sc_u)

        # Ground caveat separately: only check explicit <!-- cite: --> or accession-paired mentions,
        # never misattributing method/QC citations (e.g. SoupX) in caveats as dataset authors.
        if cav.strip():
            if _RAW_CITE_HINT_RE.search(cav):
                claim_had_activity = True
                claim_had_cite_marker = True
                cc, cu, cchk, caccs, caids, cunres, _ = _check_markdown_text_against_catalog(
                    cav, catalog, report_label=f"data_asset:{aid}.caveat"
                )
                contradictions.extend(cc)
                unverified.extend(cu)
                checked_items += cchk
                if cunres:
                    has_unresolved_ref = True
                for nacc in caccs:
                    _mark_accession_relevant(nacc)
                for maid in caids:
                    _mark_asset_id_relevant(maid)
            elif reg_acc_re is not None and reg_acc_re.search(cav):
                claim_had_activity = True
                cc, cu, cchk, caccs = _check_accession_pairings_in_chunk(
                    cav,
                    catalog,
                    reg_acc_re,
                    target_label_fn=lambda _pos, _rec, _aid=aid: f"data_asset:{_aid}.caveat",
                    extra_fn=lambda _pos, _rec, _aid=aid: {"asset_id": _aid},
                )
                contradictions.extend(cc)
                unverified.extend(cu)
                checked_items += cchk
                for nacc in caccs:
                    _mark_accession_relevant(nacc)

        # Check unregistered public study accessions in description and caveat separately.
        for field_text, field_label in ((desc, f"data_asset:{aid}"), (cav, f"data_asset:{aid}.caveat")):
            if not field_text.strip():
                continue
            for m_pub in _PUBLIC_STUDY_ACCESSION_RE.finditer(field_text):
                tok = m_pub.group(1)
                ntok = _norm_acc(tok)
                if ntok not in catalog.by_accession:
                    claim_had_activity = True
                    if ntok in catalog.broken_paths_by_accession:
                        _mark_accession_relevant(ntok)
                        continue
                    has_unresolved_ref = True
                    unverified.append(
                        _issue(
                            "unverified",
                            "metadata_accession_unregistered",
                            f"{field_label}#{tok}",
                            (
                                f"data_asset {aid!r} mentions study accession {tok!r}, "
                                "which is not registered in any data/metadata/*/source.json"
                            ),
                            asset_id=aid,
                            accession=tok,
                        )
                    )

    # Rules 1, 3, 4: Ground anchored Markdown report section (or full report when unanchored)
    if norm_report:
        if rep_err == "changed":
            claim_had_activity = True
            contradictions.append(
                _issue(
                    "contradiction",
                    "source_changed_during_verification",
                    norm_report,
                    f"Markdown report {norm_report!r} changed while metadata grounding was in progress",
                    report=norm_report,
                    source_path=norm_report,
                )
            )
        elif rep_err in ("unsafe", "invalid"):
            claim_had_activity = True
            contradictions.append(
                _issue(
                    "contradiction",
                    "metadata_report_unsafe_path",
                    norm_report,
                    rep_detail or f"Markdown report {norm_report!r} is not a safe contained regular file",
                    report=norm_report,
                )
            )
        elif rep_err is None and report_text is not None:
            import claim_prose_anchors as cpa  # noqa: PLC0415
            from claim_model import ClaimLedgerError  # noqa: PLC0415

            target_text: str | None = None
            line_offset = 0
            try:
                sec_text, anchor_method, start_line_1based, has_any_claim_anchor = (
                    cpa.extract_claim_section_from_text(report_text, claim)
                )
            except ClaimLedgerError as exc:
                if _RAW_CITE_HINT_RE.search(report_text) or _PUBLIC_STUDY_ACCESSION_RE.search(report_text):
                    claim_had_activity = True
                    contradictions.append(
                        _issue(
                            "contradiction",
                            "metadata_md_unclosed_fence",
                            norm_report,
                            f"{norm_report}: {exc}",
                            report=norm_report,
                        )
                    )
                sec_text = None
                anchor_method = None
                start_line_1based = None
                has_any_claim_anchor = True

            if sec_text is not None:
                target_text = sec_text
                line_offset = (start_line_1based - 1) if start_line_1based is not None else 0
            elif isinstance(anchor_method, str) and anchor_method.startswith("ambiguous_"):
                if _RAW_CITE_HINT_RE.search(report_text) or _PUBLIC_STUDY_ACCESSION_RE.search(report_text):
                    claim_had_activity = True
                    unverified.append(
                        _issue(
                            "unverified",
                            "metadata_md_ambiguous_anchor",
                            norm_report,
                            (
                                f"{norm_report}: cannot scope metadata/citation grounding for claim "
                                f"{getattr(claim, 'id', '?')!r} ({anchor_method})"
                            ),
                            report=norm_report,
                        )
                    )
            elif not has_any_claim_anchor:
                target_text = report_text
                line_offset = 0

            if target_text is not None:
                (
                    r_c,
                    r_u,
                    r_checked,
                    r_accs,
                    r_aids,
                    r_unres,
                    r_had_cite,
                ) = _check_markdown_text_against_catalog(
                    target_text,
                    catalog,
                    report_label=norm_report,
                    line_offset=line_offset,
                )
                if r_c or r_u or r_checked or r_accs or r_aids or r_unres or r_had_cite:
                    claim_had_activity = True
                if r_unres:
                    has_unresolved_ref = True
                if r_had_cite:
                    claim_had_cite_marker = True
                contradictions.extend(r_c)
                unverified.extend(r_u)
                checked_items += r_checked
                for nacc in r_accs:
                    _mark_accession_relevant(nacc)
                for maid in r_aids:
                    _mark_asset_id_relevant(maid)

    # If this claim had an unresolved dataset reference (unknown cite target or unregistered
    # accession), any broken/unsafe scanned sidecar under data/metadata/*/source.json could
    # have defined that dataset, so surface those failures and hash them into this claim.
    if has_unresolved_ref and catalog.broken_scanned_paths:
        claim_had_activity = True
        for bpath in catalog.broken_scanned_paths:
            relevant_paths.add(bpath)
            contradictions.extend(catalog.path_contradictions.get(bpath, ()))
            unverified.extend(catalog.path_unverified.get(bpath, ()))

    if catalog.discovery_root_unsafe and claim_had_cite_marker:
        claim_had_activity = True
        contradictions.extend(catalog.discovery_root_unsafe)

    contradictions = _dedup_issues(contradictions)
    unverified = _dedup_issues(unverified)
    relevant_file_hashes = {
        p: catalog.file_hashes[p]
        for p in sorted(relevant_paths)
        if p in catalog.file_hashes
    }

    if not claim_had_activity and not relevant_file_hashes and not contradictions and not unverified:
        return [], {}, [], []

    active_overrides: list[dict[str, Any]] = []
    for acc in sorted(matched_recs):
        rec = matched_recs[acc]
        for ov in rec.metadata_overrides:
            active_overrides.append({
                "accession": rec.accession,
                "asset_id": rec.asset_id,
                "source_file": rec.path,
                **ov,
            })

    b_status = "contradiction" if contradictions else ("unverified" if unverified else "verified")
    binding_rec: dict[str, Any] = {
        "source_files": sorted(relevant_file_hashes.keys()),
        "matched_accessions": sorted(matched_recs.keys()),
        "checked_items": checked_items,
        "active_overrides": active_overrides,
        "status": b_status,
        "issues": contradictions + unverified,
    }
    return [binding_rec], relevant_file_hashes, contradictions, unverified


def verify_metadata_bindings(
    claim: Any,
    ledger: Any,
    *,
    repo_root: Path,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify dataset citation & metadata grounding for one claim (100% offline).

    Silent no-op when ``claim`` has neither a Markdown report nor ``data_assets``,
    when the repository has no ``source.json`` sidecars or explicit ``source_file``
    declarations, or when ``claim`` does not reference any dataset sidecars.
    """
    return _evaluate_claim_metadata(
        claim,
        ledger,
        repo_root=repo_root,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )


def collect_active_metadata_overrides(
    ledger: Any,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return active ``metadata_overrides`` derived from actual claim-scoped bindings for ``plan-review``."""
    explicit_sfs = _explicit_source_files_for_ledger(ledger, claim=None)
    catalog = _load_source_catalog(repo_root, explicit_source_files=explicit_sfs)
    if not catalog.records:
        return []

    cmap = ledger.claim_map() if hasattr(ledger, "claim_map") else {}
    target_cids = list(claim_ids) if claim_ids is not None else sorted(cmap.keys())
    if not target_cids:
        return []

    grouped: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for cid in target_cids:
        claim = cmap.get(cid)
        if claim is None:
            continue
        bindings, _fh, _c, _u = _evaluate_claim_metadata(
            claim, ledger, repo_root=repo_root, _catalog=catalog
        )
        for b in bindings:
            for ov in b.get("active_overrides") or ():
                key = (
                    str(ov.get("accession", "")),
                    str(ov.get("source_file", "")),
                    str(ov.get("scope", "")),
                    str(ov.get("upstream_label", "")),
                    str(ov.get("verified_label", "")),
                )
                existing = grouped.get(key)
                if existing is None:
                    entry: dict[str, Any] = {
                        "accession": ov["accession"],
                        "asset_id": ov.get("asset_id"),
                        "source_file": ov["source_file"],
                        "claims": [cid],
                        "scope": ov["scope"],
                        "upstream_label": ov["upstream_label"],
                        "verified_label": ov["verified_label"],
                        "evidence": ov["evidence"],
                    }
                    if "note" in ov:
                        entry["note"] = ov["note"]
                    grouped[key] = entry
                elif cid not in existing["claims"]:
                    existing["claims"].append(cid)

    out = [grouped[k] for k in sorted(grouped)]
    for entry in out:
        entry["claims"] = sorted(entry["claims"])
    return out


# ---------------------------------------------------------------------------
# Pure bibliographic parsers + optional online ingest-time resolver (`fetch`)
# ---------------------------------------------------------------------------


def parse_geo_soft_quick(
    soft_text: str,
    *,
    expected_accession: str | None = None,
) -> dict[str, Any]:
    """Parse GEO quick SOFT text for Series ID, PubMed ID, BioProject secondary accession, and title.

    Requires an explicit ``^SERIES = <accession>`` header (and matching
    ``expected_accession`` when provided) so HTTP-200 error pages or mismatched
    responses can never be recorded as verified GEO resolution.
    """
    series_ids: list[str] = []
    pmids: list[str] = []
    secondary: list[str] = []
    title: str | None = None
    for raw_line in soft_text.splitlines():
        line = raw_line.strip()
        if line.startswith("^SERIES = "):
            val = line[len("^SERIES = ") :].strip()
            if val and val not in series_ids:
                series_ids.append(val)
        elif line.startswith("!Series_title = ") and title is None:
            val = line[len("!Series_title = ") :].strip()
            if val:
                title = val
        elif line.startswith("!Series_pubmed_id = "):
            val = line[len("!Series_pubmed_id = ") :].strip()
            if _PMID_STRICT_RE.fullmatch(val) and val not in pmids:
                pmids.append(val)
        elif line.startswith("!Series_relation = "):
            # Only promote equivalent dataset identifiers (BioProject/SRA/ENA/DDBJ),
            # never SubSeries / SuperSeries / Reanalysis links to distinct GEO series.
            rel_val = line[len("!Series_relation = ") :].strip()
            if rel_val.lower().startswith(("bioproject:", "sra:", "ena:", "ddbj:")):
                for m in _PUBLIC_STUDY_ACCESSION_RE.finditer(rel_val):
                    tok = m.group(1)
                    if tok not in secondary:
                        secondary.append(tok)

    if not series_ids:
        raise ValueError("GEO SOFT response does not contain a '^SERIES = <accession>' header")
    if len(series_ids) > 1:
        raise ValueError(f"GEO SOFT response returned multiple series headers: {series_ids!r}")
    series_acc = series_ids[0]
    if expected_accession is not None and _norm_acc(series_acc) != _norm_acc(expected_accession):
        raise ValueError(
            f"GEO SOFT returned series {series_acc!r}, expected {expected_accession!r}"
        )

    return {
        "series_accession": series_acc,
        "title": title,
        "pmids": pmids,
        "secondary_accessions": secondary,
    }


def _surname_from_pubmed_author(author_name: str) -> str:
    """Extract family name from PubMed 'Surname Initials' format (e.g. 'Zheng Y' -> 'Zheng')."""
    parts = author_name.strip().split()
    if len(parts) <= 1:
        return author_name.strip()
    # Trailing token of 1-4 uppercase letters is initials in PubMed esummary.
    if re.fullmatch(r"[A-Z]{1,4}", parts[-1]):
        return " ".join(parts[:-1])
    return parts[0]


def parse_pubmed_esummary(doc: dict[str, Any], pmid: str) -> dict[str, Any]:
    """Extract normalized citation fields from an NCBI E-utilities esummary JSON response."""
    result = doc.get("result")
    if not isinstance(result, dict):
        raise ValueError("PubMed esummary response missing 'result' object")
    rec = result.get(str(pmid))
    if not isinstance(rec, dict):
        raise ValueError(f"PubMed esummary response missing record for PMID {pmid!r}")
    if rec.get("error"):
        raise ValueError(f"PubMed esummary returned error for PMID {pmid!r}: {rec['error']!r}")
    authors = rec.get("authors")
    first_author: str | None = None
    if isinstance(authors, list) and authors:
        first_entry = authors[0]
        if isinstance(first_entry, dict) and isinstance(first_entry.get("name"), str):
            first_author = _surname_from_pubmed_author(first_entry["name"])
    if not first_author and isinstance(rec.get("sortfirstauthor"), str) and rec["sortfirstauthor"].strip():
        first_author = _surname_from_pubmed_author(rec["sortfirstauthor"])

    year: int | None = None
    pubdate = str(rec.get("pubdate") or rec.get("epubdate") or "")
    m_yr = _YEAR_RE.search(pubdate)
    if m_yr:
        year = int(m_yr.group(1))

    doi: str | None = None
    for aid in rec.get("articleids") or ():
        if isinstance(aid, dict) and aid.get("idtype") == "doi" and isinstance(aid.get("value"), str):
            cand = aid["value"].strip()
            if _DOI_STRICT_RE.fullmatch(cand):
                doi = cand
                break

    if not first_author and not doi:
        raise ValueError(f"PubMed esummary record for PMID {pmid!r} contains no bibliographic metadata")

    journal = rec.get("fulljournalname") or rec.get("source")
    title = rec.get("title")
    out: dict[str, Any] = {"pmid": str(pmid)}
    if first_author:
        out["first_author"] = first_author
        out["authors_short"] = f"{first_author} et al." if isinstance(authors, list) and len(authors) > 1 else first_author
    if year is not None:
        out["year"] = year
    if isinstance(journal, str) and journal.strip():
        out["journal"] = journal.strip()
    if doi:
        out["doi"] = doi
    if isinstance(title, str) and title.strip():
        out["title"] = title.strip().rstrip(".")
    return out


def parse_crossref_work(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized citation fields from a Crossref ``/works/<doi>`` JSON response."""
    msg = doc.get("message")
    if not isinstance(msg, dict):
        raise ValueError("Crossref response missing 'message' object")
    authors = msg.get("author")
    first_author: str | None = None
    if isinstance(authors, list) and authors:
        a0 = authors[0]
        if isinstance(a0, dict):
            fam = a0.get("family") or a0.get("name")
            if isinstance(fam, str) and fam.strip():
                first_author = fam.strip()

    year: int | None = None
    for date_key in ("published-print", "published-online", "issued", "created"):
        part = msg.get(date_key)
        if isinstance(part, dict):
            dps = part.get("date-parts")
            if isinstance(dps, list) and dps and isinstance(dps[0], list) and dps[0]:
                raw_y = dps[0][0]
                if not isinstance(raw_y, bool) and isinstance(raw_y, int) and 1900 <= raw_y <= 2100:
                    year = raw_y
                    break

    out: dict[str, Any] = {}
    if first_author:
        out["first_author"] = first_author
        out["authors_short"] = f"{first_author} et al." if isinstance(authors, list) and len(authors) > 1 else first_author
    if year is not None:
        out["year"] = year
    ct = msg.get("container-title")
    if isinstance(ct, list) and ct and isinstance(ct[0], str) and ct[0].strip():
        out["journal"] = ct[0].strip()
    raw_doi = msg.get("DOI")
    if isinstance(raw_doi, str) and _DOI_STRICT_RE.fullmatch(raw_doi.strip()):
        out["doi"] = raw_doi.strip()
    titles = msg.get("title")
    if isinstance(titles, list) and titles and isinstance(titles[0], str) and titles[0].strip():
        out["title"] = titles[0].strip()
    if not first_author and "doi" not in out:
        raise ValueError("Crossref work response contains no bibliographic metadata")
    return out


def _http_get_text(url: str, *, timeout_s: float = _FETCH_TIMEOUT_S) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Refusing non-HTTPS URL {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json, text/plain"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
        data = resp.read(_FETCH_MAX_BYTES + 1)
    if len(data) > _FETCH_MAX_BYTES:
        raise ValueError(f"Response from {parsed.netloc} exceeded {_FETCH_MAX_BYTES} byte cap")
    return data.decode("utf-8", errors="replace")


def fetch_dataset_source(
    *,
    accession: str,
    asset_id: str | None = None,
    doi: str | None = None,
    pmid: str | None = None,
    http_get_fn: Any = None,
) -> dict[str, Any]:
    """Resolve bibliographic metadata via GEO SOFT / PubMed / Crossref and build a v1 ``source.json`` dict."""
    acc = accession.strip()
    if not _ACCESSION_TOKEN_RE.fullmatch(acc):
        raise ValueError(f"Invalid accession {accession!r}")
    getter = http_get_fn or _http_get_text

    via_parts: list[str] = []
    secondary: list[str] = []
    resolved_pmid = pmid.strip() if isinstance(pmid, str) and pmid.strip() else None
    resolved_doi = doi.strip() if isinstance(doi, str) and doi.strip() else None
    if resolved_pmid is not None and not _PMID_STRICT_RE.fullmatch(resolved_pmid):
        raise ValueError(f"Invalid PMID {resolved_pmid!r}")
    if resolved_doi is not None:
        resolved_doi = _clean_trailing_doi_punct(_norm_doi(resolved_doi))
        if not _DOI_STRICT_RE.fullmatch(resolved_doi):
            raise ValueError(f"Invalid DOI {doi!r}")

    if _FETCH_GEO_RE.fullmatch(acc.upper()):
        geo_url = (
            "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?"
            + urllib.parse.urlencode({"acc": acc.upper(), "targ": "self", "form": "text", "view": "quick"})
        )
        soft_info = parse_geo_soft_quick(getter(geo_url), expected_accession=acc.upper())
        via_parts.append("geo_soft")
        for sec in soft_info["secondary_accessions"]:
            if _norm_acc(sec) != _norm_acc(acc) and sec not in secondary:
                secondary.append(sec)
        if soft_info["pmids"]:
            if resolved_pmid is None:
                resolved_pmid = soft_info["pmids"][0]
            elif resolved_pmid not in soft_info["pmids"]:
                raise ValueError(
                    f"Conflicting identifiers: GEO {acc} lists PMID(s) {soft_info['pmids']!r}, "
                    f"which disagree with requested PMID {resolved_pmid!r}"
                )

    cit_merged: dict[str, Any] = {}
    pm_cit: dict[str, Any] | None = None
    if resolved_pmid is not None:
        pm_url = (
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?"
            + urllib.parse.urlencode({"db": "pubmed", "id": resolved_pmid, "retmode": "json"})
        )
        pm_doc = json.loads(getter(pm_url))
        pm_cit = parse_pubmed_esummary(pm_doc, resolved_pmid)
        pm_doi = pm_cit.get("doi")
        if resolved_doi is not None and pm_doi is not None:
            if _norm_doi(pm_doi) != _norm_doi(resolved_doi):
                raise ValueError(
                    f"Conflicting identifiers: PMID {resolved_pmid!r} resolves to DOI {pm_doi!r}, "
                    f"which disagrees with requested DOI {resolved_doi!r}"
                )
        cit_merged.update(pm_cit)
        via_parts.append("pubmed")
        if resolved_doi is None and pm_doi:
            resolved_doi = pm_doi

    if resolved_doi is not None:
        cr_url = "https://api.crossref.org/works/" + urllib.parse.quote(resolved_doi, safe="")
        cr_doc = json.loads(getter(cr_url))
        cr_cit = parse_crossref_work(cr_doc)
        cr_doi = cr_cit.get("doi")
        if cr_doi is not None and _norm_doi(cr_doi) != _norm_doi(resolved_doi):
            raise ValueError(
                f"Conflicting identifiers: Crossref returned DOI {cr_doi!r} "
                f"for requested DOI {resolved_doi!r}"
            )
        if pm_cit is not None and pm_cit.get("doi") is None:
            # When PubMed omitted a DOI, cross-check bibliographic agreement before combining PMID + Crossref.
            pm_auth = pm_cit.get("first_author")
            cr_auth = cr_cit.get("first_author")
            if pm_auth and cr_auth and _norm_author(pm_auth) != _norm_author(cr_auth):
                raise ValueError(
                    f"Conflicting PubMed and Crossref records: PMID {resolved_pmid!r} has "
                    f"first_author {pm_auth!r}, while DOI {resolved_doi!r} has {cr_auth!r}"
                )
            pm_yr = pm_cit.get("year")
            cr_yr = cr_cit.get("year")
            if isinstance(pm_yr, int) and isinstance(cr_yr, int) and abs(pm_yr - cr_yr) > 1:
                raise ValueError(
                    f"Conflicting PubMed and Crossref records: PMID {resolved_pmid!r} has "
                    f"year {pm_yr}, while DOI {resolved_doi!r} has {cr_yr}"
                )
        # Crossref gives structured family names and authoritative DOI/year; keep verified PubMed PMID.
        cit_merged.update(cr_cit)
        if resolved_pmid is not None:
            cit_merged["pmid"] = resolved_pmid
        via_parts.append("crossref")

    doc: dict[str, Any] = {
        "schema": SOURCE_SCHEMA,
        "accession": acc,
    }
    if asset_id and asset_id.strip():
        doc["asset_id"] = asset_id.strip()
    if secondary:
        doc["secondary_accessions"] = secondary
    if "first_author" in cit_merged and "year" in cit_merged:
        doc["citation"] = cit_merged
    doc["verified_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc["verified_via"] = "+".join(via_parts) if via_parts else "manual"
    doc["metadata_overrides"] = []

    _rec, err = validate_dataset_source_doc(doc, "source.json")
    if err is not None:
        raise ValueError(err)
    return doc


# ---------------------------------------------------------------------------
# Standalone CLI (`validate`, `check`, `fetch`)
# ---------------------------------------------------------------------------


def _ensure_contained_parent_dirs(target: Path, root: Path) -> None:
    """Validate existing ancestors under ``root`` without following symlinks, creating missing parents."""
    mycelium_locks._real_directory(root)
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise mycelium_locks.LockError(f"target escapes coordination root: {target}") from exc
    if not relative.parts:
        raise mycelium_locks.LockError(f"target equals coordination root: {target}")
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            try:
                current.mkdir(mode=0o755)
            except FileExistsError:
                pass
            mycelium_locks._real_directory(current)
            continue
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise mycelium_locks.LockError(f"unsafe non-directory path: {current}")


def write_dataset_source_preserving_overrides(
    doc: dict[str, Any],
    target: Path,
    repo_root: Path,
    *,
    explicit_asset_id: str | None = None,
) -> dict[str, Any]:
    """Safely create parent dirs and atomically write ``source.json``, preserving authored fields.

    If ``target`` already exists, validates it under the durable lock, refuses to overwrite
    corrupted files or records belonging to a different accession, and preserves authored
    ``metadata_overrides``, existing ``asset_id`` (unless overridden via ``explicit_asset_id``),
    and manually added ``secondary_accessions``.
    """
    root_abs = Path(os.path.abspath(repo_root))
    target_abs = Path(os.path.abspath(target))
    _ensure_contained_parent_dirs(target_abs, root_abs)
    mycelium_locks.preflight_target(target_abs, root=root_abs)
    rel_posix = target_abs.relative_to(root_abs).as_posix()

    with mycelium_locks.durable_path_lock(target_abs, root=root_abs):
        mycelium_locks.preflight_target(target_abs, root=root_abs)
        merged = dict(doc)
        existing_text, _sha, _ident, _parts, err_k, err_d = cmr.read_contained_utf8(
            rel_posix, root_abs, max_bytes=_MAX_SOURCE_JSON_BYTES
        )
        if err_k == "missing":
            pass
        elif err_k is not None or existing_text is None:
            raise ValueError(
                f"refusing to overwrite unreadable or unsafe existing file {rel_posix!r}: {err_d or err_k}"
            )
        else:
            try:
                existing_doc = crv.load_json_strict_keys(existing_text)
            except (ValueError, RecursionError) as exc:
                raise ValueError(
                    f"refusing to overwrite malformed JSON in existing {rel_posix!r}: {exc}"
                ) from exc
            existing_rec, val_err = validate_dataset_source_doc(existing_doc, rel_posix)
            if val_err is not None or existing_rec is None:
                raise ValueError(
                    f"refusing to overwrite invalid existing {rel_posix!r}: {val_err}"
                )
            if _norm_acc(existing_rec.accession) != _norm_acc(str(merged.get("accession", ""))):
                raise ValueError(
                    f"refusing to overwrite {rel_posix!r}: existing accession {existing_rec.accession!r} "
                    f"differs from fetched accession {merged.get('accession')!r}"
                )
            # Preserve authored metadata_overrides (never wipe documented sample-label corrections).
            if existing_rec.metadata_overrides:
                merged["metadata_overrides"] = [dict(ov) for ov in existing_rec.metadata_overrides]
            # Preserve existing citation and provenance when refresh resolved no new citation.
            if existing_rec.citation is not None and "citation" not in merged:
                merged["citation"] = dict(existing_rec.citation)
                old_via = existing_rec.verified_via or "manual"
                new_via = str(merged.get("verified_via") or "manual")
                via_tokens: list[str] = []
                for tok in old_via.split("+") + new_via.split("+"):
                    tok = tok.strip()
                    if tok and tok not in via_tokens:
                        via_tokens.append(tok)
                if via_tokens:
                    merged["verified_via"] = "+".join(via_tokens)
                if existing_rec.verified_at and new_via == "manual":
                    merged["verified_at"] = existing_rec.verified_at
            # Preserve existing asset_id when the caller did not supply --asset-id.
            if not explicit_asset_id and existing_rec.asset_id and "asset_id" not in merged:
                merged["asset_id"] = existing_rec.asset_id
            # Merge secondary_accessions without losing manually documented aliases.
            if existing_rec.secondary_accessions:
                combined_sec: list[str] = list(merged.get("secondary_accessions") or ())
                seen_sec = {_norm_acc(str(merged["accession"]))} | {_norm_acc(s) for s in combined_sec}
                for s in existing_rec.secondary_accessions:
                    ns = _norm_acc(s)
                    if ns not in seen_sec:
                        seen_sec.add(ns)
                        combined_sec.append(s)
                if combined_sec:
                    merged["secondary_accessions"] = combined_sec

        _rec, merged_err = validate_dataset_source_doc(merged, rel_posix)
        if merged_err is not None:
            raise ValueError(merged_err)
        rendered = json.dumps(merged, indent=2, allow_nan=False) + "\n"
        mycelium_locks.atomic_write_text(target_abs, rendered, root=root_abs)
        return merged


def _cmd_validate(args: argparse.Namespace) -> int:
    repo_root = Path(os.path.abspath(args.repo)) if args.repo else Path.cwd().resolve()
    explicit: list[tuple[str, str]] = []
    if args.file:
        for idx, raw_f in enumerate(args.file):
            p = Path(raw_f)
            if p.is_absolute():
                try:
                    rel = p.relative_to(repo_root).as_posix()
                except ValueError:
                    print(f"dataset_source_check: {raw_f} is outside repo root {repo_root}", file=sys.stderr)
                    return 2
            else:
                rel = raw_f
            explicit.append((f"cli:{idx}", rel))
    catalog = _load_source_catalog(repo_root, explicit_source_files=explicit)
    payload = {
        "valid": not catalog.contradictions and not catalog.unverified,
        "source_files": sorted(catalog.file_hashes.keys()),
        "records": len(catalog.records),
        "contradictions": catalog.contradictions,
        "unverified": catalog.unverified,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"dataset_source_check validate: {len(catalog.records)} valid source.json file(s), "
            f"{len(catalog.contradictions)} error(s), {len(catalog.unverified)} warning(s)"
        )
        for item in catalog.contradictions + catalog.unverified:
            print(f"  [{item['verdict']}] {item['code']} {item['target']}: {item['message']}")
    return 0 if payload["valid"] else 1


def _cmd_check(args: argparse.Namespace) -> int:
    repo_root = Path(os.path.abspath(args.repo)) if args.repo else Path.cwd().resolve()
    catalog = _load_source_catalog(repo_root)
    contradictions = list(catalog.contradictions)
    unverified = list(catalog.unverified)
    checked_files: list[str] = []

    if catalog.has_any_source_config or catalog.discovery_root_unsafe:
        for raw_md in args.markdown or ():
            p = Path(raw_md)
            if p.is_absolute():
                try:
                    rel = p.relative_to(repo_root).as_posix()
                except ValueError:
                    print(f"dataset_source_check: {raw_md} is outside repo root {repo_root}", file=sys.stderr)
                    return 2
            else:
                rel = raw_md
            norm = _normalize_repo_rel_posix(rel)
            if not norm:
                print(f"dataset_source_check: unsafe path {raw_md!r}", file=sys.stderr)
                return 2
            text, _sha, _ident, _parts, err_k, err_d = cmr.read_contained_utf8(norm, repo_root)
            if err_k is not None or text is None:
                print(f"dataset_source_check: cannot read {norm}: {err_d or err_k}", file=sys.stderr)
                return 2
            if not catalog.has_any_source_config:
                if catalog.discovery_root_unsafe and _RAW_CITE_HINT_RE.search(text):
                    checked_files.append(norm)
                    contradictions.extend(catalog.discovery_root_unsafe)
                continue
            checked_files.append(norm)
            r_c, r_u, _cnt, _accs, _aids, _unres, r_had_cite = _check_markdown_text_against_catalog(
                text, catalog, report_label=norm
            )
            contradictions.extend(r_c)
            unverified.extend(r_u)
            if r_had_cite and catalog.discovery_root_unsafe:
                contradictions.extend(catalog.discovery_root_unsafe)

    contradictions = _dedup_issues(contradictions)
    unverified = _dedup_issues(unverified)
    passed = not contradictions and (not args.strict or not unverified)
    payload = {
        "passed": passed,
        "source_files": sorted(catalog.file_hashes.keys()),
        "checked_markdown": checked_files,
        "contradictions": contradictions,
        "unverified": unverified,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"dataset_source_check: {len(catalog.records)} source record(s), "
            f"{len(contradictions)} contradiction(s), {len(unverified)} unverified"
        )
        for item in contradictions + unverified:
            print(f"  [{item['verdict']}] {item['code']} {item['target']}: {item['message']}")
    return 0 if passed else 1


def _cmd_fetch(args: argparse.Namespace) -> int:
    try:
        doc = fetch_dataset_source(
            accession=args.accession,
            asset_id=args.asset_id,
            doi=args.doi,
            pmid=args.pmid,
        )
    except (ValueError, urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        print(f"dataset_source_check fetch failed: {exc}", file=sys.stderr)
        return 1

    if args.write:
        repo_root = Path(os.path.abspath(args.repo)) if args.repo else Path.cwd().resolve()
        target = Path(args.write)
        if not target.is_absolute():
            target = repo_root / target
        try:
            write_dataset_source_preserving_overrides(
                doc,
                target,
                repo_root,
                explicit_asset_id=args.asset_id,
            )
        except (mycelium_locks.LockError, OSError, ValueError) as exc:
            print(f"dataset_source_check: failed to write {target}: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {Path(os.path.abspath(target))}")
        return 0
    print(json.dumps(doc, indent=2, allow_nan=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dataset_source_check.py")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="validate data/metadata/*/source.json files")
    p_val.add_argument("--repo", default=None, help="repository root (default: cwd)")
    p_val.add_argument("--file", action="append", default=None, help="extra source.json path to validate")
    p_val.add_argument("--json", action="store_true")

    p_chk = sub.add_parser("check", help="offline-check Markdown reports against data/metadata/*/source.json")
    p_chk.add_argument("markdown", nargs="*", help="Markdown report file(s) to check")
    p_chk.add_argument("--repo", default=None, help="repository root (default: cwd)")
    p_chk.add_argument("--strict", action="store_true", help="treat unverified unregistered accessions as failure")
    p_chk.add_argument("--json", action="store_true")

    p_fetch = sub.add_parser("fetch", help="online ingest-time lookup via GEO SOFT / PubMed / Crossref")
    p_fetch.add_argument("--accession", required=True, help="primary dataset accession (e.g. GSE223003)")
    p_fetch.add_argument("--asset-id", default=None, help="optional claims.json data_asset id")
    p_fetch.add_argument("--doi", default=None, help="optional DOI")
    p_fetch.add_argument("--pmid", default=None, help="optional PubMed ID")
    p_fetch.add_argument("--repo", default=None, help="repository root for --write (default: cwd)")
    p_fetch.add_argument("--write", default=None, help="write validated source.json atomically to this path")

    args = parser.parse_args(argv)
    if args.command == "validate":
        return _cmd_validate(args)
    if args.command == "check":
        return _cmd_check(args)
    return _cmd_fetch(args)


if __name__ == "__main__":
    sys.exit(main())
