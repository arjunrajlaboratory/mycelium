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
_YEAR_RE = re.compile(r"(?<![0-9])((?:19|20)[0-9]{2})(?![0-9])")
_INLINE_DOI_RE = re.compile(
    r"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?(10\.[0-9]{4,9}/[^\s,;)\]>\"'`]+)",
    re.IGNORECASE,
)
_INLINE_PMID_RE = re.compile(r"\bPMID\s*:?\s*([0-9]{4,12})\b", re.IGNORECASE)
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


def _norm_doi(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^doi:\s*", "", s, flags=re.IGNORECASE)
    return s.rstrip(".").lower()


def _norm_acc(acc: str) -> str:
    return acc.strip().upper()


def _clean_trailing_doi_punct(raw_doi: str) -> str:
    return raw_doi.rstrip(".,;:)]>}")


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
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Safely enumerate ``data/metadata/<dataset>/source.json`` paths without following symlinks.

    Returns ``(rel_paths, contradictions, unverified)``.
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
            return [], [], []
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
            )
        return (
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
            [
                _issue(
                    "contradiction",
                    "source_changed_during_verification",
                    "data/metadata",
                    "repository root changed while scanning data/metadata",
                    source_path="data/metadata",
                )
            ],
            [],
        )

    candidates: list[str] = []
    unverified: list[dict[str, Any]] = []
    try:
        try:
            with os.scandir(parent_fd) as entries:
                names: list[tuple[str, bool]] = []
                for entry in entries:
                    if len(names) >= MAX_METADATA_DIRS:
                        unverified.append(
                            _issue(
                                "unverified",
                                "metadata_scan_cap_exceeded",
                                "data/metadata",
                                f"data/metadata exceeds {MAX_METADATA_DIRS} entries; scan truncated",
                            )
                        )
                        break
                    try:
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
            return [], [], unverified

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

    return sorted(candidates), [], unverified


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

    Shares exact discovery semantics with :func:`verify_metadata_bindings` so
    ``claim_dag_eval`` and ``claim_provenance_verifier`` always hash identical sets.
    """
    if not _claim_has_metadata_scope(claim):
        return []
    cands, _c, _u = _scan_metadata_source_candidates(repo_root)
    all_cands: list[str] = list(cands)
    seen_c: set[str] = set(all_cands)
    for _aid, raw_sf in _explicit_source_files_for_ledger(ledger, claim=claim):
        norm = _normalize_repo_rel_posix(raw_sf)
        if norm and norm not in seen_c:
            seen_c.add(norm)
            all_cands.append(norm)

    if not all_cands:
        return []

    out: list[str] = []
    seen_out: set[str] = set(already_discovered)
    for rel in sorted(all_cands):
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


def _load_source_catalog(
    repo_root: Path,
    *,
    explicit_source_files: list[tuple[str, str]] = (),
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> _SourceCatalog:
    """Discover, read, hash, validate, and index all ``source.json`` sidecars."""
    scanned_paths, scan_c, scan_u = _scan_metadata_source_candidates(
        repo_root, snapshot_registry=snapshot_registry, root_dev_ino=root_dev_ino
    )
    contradictions: list[dict[str, Any]] = list(scan_c)
    unverified: list[dict[str, Any]] = list(scan_u)
    file_hashes: dict[str, str] = {}

    # Preserve deterministic order: scanned data/metadata/*/source.json + explicit DataAsset.source_file
    load_targets: list[tuple[str, str | None]] = [(p, None) for p in scanned_paths]
    seen_targets: set[str] = set(scanned_paths)
    has_any_config = bool(scanned_paths or explicit_source_files or scan_c)

    for aid, raw_sf in explicit_source_files:
        norm = _normalize_repo_rel_posix(raw_sf)
        if norm is None:
            contradictions.append(
                _issue(
                    "contradiction",
                    "metadata_source_unsafe_path",
                    f"data_asset:{aid}",
                    f"data_asset {aid!r} source_file {raw_sf!r} is not a safe repo-relative path",
                    asset_id=aid,
                    source_file=_safe_utf8_diag(raw_sf),
                )
            )
            continue
        if norm not in seen_targets:
            seen_targets.add(norm)
            load_targets.append((norm, aid))

    records: list[DatasetSourceRecord] = []
    by_asset_id: dict[str, DatasetSourceRecord] = {}
    by_accession: dict[str, DatasetSourceRecord] = {}
    by_path: dict[str, DatasetSourceRecord] = {}
    loaded_by_dev_ino: dict[tuple[int, int], DatasetSourceRecord] = {}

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
                unverified.append(
                    _issue(
                        "unverified",
                        "metadata_source_missing",
                        rel,
                        f"data_asset {explicit_aid!r} references missing source_file {rel!r}",
                        asset_id=explicit_aid,
                        source_file=rel,
                    )
                )
            continue
        if err_kind == "changed":
            contradictions.append(
                _issue(
                    "contradiction",
                    "source_changed_during_verification",
                    rel,
                    err_detail or f"{rel} changed while verification was in progress",
                    source_file=rel,
                    source_path=rel,
                )
            )
            continue
        if err_kind in ("unsafe", "invalid"):
            contradictions.append(
                _issue(
                    "contradiction",
                    "metadata_source_unsafe_path",
                    rel,
                    err_detail or f"{rel} is not a safe contained regular file",
                    source_file=rel,
                )
            )
            continue
        if err_kind is not None or text is None:
            if err_kind == "unreadable" and sha is not None:
                contradictions.append(
                    _issue(
                        "contradiction",
                        "metadata_source_invalid",
                        rel,
                        err_detail or f"{rel} is not valid UTF-8 JSON",
                        source_file=rel,
                    )
                )
            else:
                unverified.append(
                    _issue(
                        "unverified",
                        "metadata_source_unreadable",
                        rel,
                        err_detail or f"cannot read {rel}",
                        source_file=rel,
                    )
                )
            continue

        if dev_ino is not None and dev_ino in loaded_by_dev_ino:
            by_path[rel] = loaded_by_dev_ino[dev_ino]
            continue

        try:
            doc = crv.load_json_strict_keys(text)
        except (ValueError, RecursionError) as exc:
            contradictions.append(
                _issue(
                    "contradiction",
                    "metadata_source_invalid",
                    rel,
                    f"{rel}: failed strict JSON validation ({exc})",
                    source_file=rel,
                )
            )
            continue

        rec, val_err = validate_dataset_source_doc(doc, rel)
        if val_err is not None or rec is None:
            contradictions.append(
                _issue(
                    "contradiction",
                    "metadata_source_invalid",
                    rel,
                    val_err or f"{rel}: invalid dataset source record",
                    source_file=rel,
                )
            )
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
            prev_aid = by_asset_id.get(rec_with_ino.asset_id)
            if prev_aid is not None:
                contradictions.append(
                    _issue(
                        "contradiction",
                        "metadata_source_conflict",
                        rec_with_ino.asset_id,
                        (
                            f"duplicate dataset source asset_id {rec_with_ino.asset_id!r} "
                            f"in {prev_aid.path!r} and {rel!r}"
                        ),
                        source_file=rel,
                    )
                )
            else:
                by_asset_id[rec_with_ino.asset_id] = rec_with_ino

        for acc in rec_with_ino.all_accessions:
            nacc = _norm_acc(acc)
            prev_acc = by_accession.get(nacc)
            if prev_acc is not None:
                if prev_acc.citation_signature() != rec_with_ino.citation_signature():
                    contradictions.append(
                        _issue(
                            "contradiction",
                            "metadata_source_conflict",
                            acc,
                            (
                                f"conflicting citation metadata for accession {acc!r} "
                                f"between {prev_acc.path!r} and {rel!r}"
                            ),
                            source_file=rel,
                        )
                    )
            else:
                by_accession[nacc] = rec_with_ino

    return _SourceCatalog(
        records=records,
        by_asset_id=by_asset_id,
        by_accession=by_accession,
        by_path=by_path,
        file_hashes=dict(sorted(file_hashes.items())),
        contradictions=contradictions,
        unverified=unverified,
        has_any_source_config=has_any_config,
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


def _extract_attributions(snippet: str) -> list[tuple[str, int | None]]:
    """Extract explicit ``<Surname> et al. [YYYY]`` and ``<A> & <B> YYYY`` attributions."""
    found: list[tuple[str, int | None]] = []
    seen_spans: list[tuple[int, int]] = []
    for m in _ET_AL_RE.finditer(snippet):
        author = m.group(1).strip()
        year = int(m.group(2)) if m.group(2) else None
        found.append((author, year))
        seen_spans.append((m.start(), m.end()))
    for m in _TWO_AUTHOR_RE.finditer(snippet):
        if any(s <= m.start() < e for s, e in seen_spans):
            continue
        author = m.group(1).strip()
        year = int(m.group(2)) if m.group(2) else None
        found.append((author, year))
    return found


def _check_snippet_against_source(
    snippet: str,
    src: DatasetSourceRecord,
    *,
    target_label: str,
    require_citation_present: bool = False,
    allow_other_registered_authors: set[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Compare explicit author/year/DOI/PMID tokens in ``snippet`` against ``src``."""
    contras: list[dict[str, Any]] = []
    cit = src.citation
    extra_kw = dict(extra or {})

    if cit is not None:
        exp_author = cit["first_author"]
        exp_author_norm = _norm_author(exp_author)
        exp_year = cit["year"]
        exp_doi_norm = _norm_doi(cit["doi"]) if cit.get("doi") else None
        exp_pmid = cit.get("pmid")

        attributions = _extract_attributions(snippet)
        other_ok = allow_other_registered_authors or set()
        has_expected_author = bool(
            re.search(
                r"(?<![A-Za-z])" + re.escape(exp_author_norm) + r"(?![A-Za-z])",
                _norm_author(snippet),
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
                _norm_author(snippet),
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
            years_in_span = [int(m.group(1)) for m in _YEAR_RE.finditer(snippet)]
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

        # Cross-check explicit DOIs and PMIDs when present in the snippet.
        if exp_doi_norm is not None:
            for m in _INLINE_DOI_RE.finditer(snippet):
                found_doi = _norm_doi(_clean_trailing_doi_punct(m.group(1)))
                if found_doi and found_doi != exp_doi_norm:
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
        if exp_pmid is not None:
            for m in _INLINE_PMID_RE.finditer(snippet):
                found_pmid = m.group(1)
                if found_pmid != exp_pmid:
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
        for m in _PUBLIC_STUDY_ACCESSION_RE.finditer(snippet):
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

    return contras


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


def _enclosing_bracket_span(text: str, pos: int, end_pos: int) -> tuple[int, int] | None:
    """Return ``(open_idx, close_idx_incl)`` of innermost ``(...)`` or ``[...]`` enclosing ``[pos, end_pos)``."""
    pairs = {")": "(", "]": "["}
    opens = {"(": ")", "[": "]"}
    stack: list[tuple[str, int]] = []
    for i, ch in enumerate(text):
        if i >= pos:
            break
        if ch in opens:
            stack.append((ch, i))
        elif ch in pairs and stack and stack[-1][0] == pairs[ch]:
            stack.pop()
    if not stack:
        return None
    open_ch, open_idx = stack[-1]
    want_close = opens[open_ch]
    depth = 1
    for j in range(open_idx + 1, len(text)):
        c = text[j]
        if c == open_ch:
            depth += 1
        elif c == want_close:
            depth -= 1
            if depth == 0:
                if j >= end_pos:
                    return (open_idx, j + 1)
                return None
    return None


def _extract_paired_context_for_accession(
    block_text: str,
    acc_start: int,
    acc_end: int,
    reg_acc_re: re.Pattern[str],
    catalog: _SourceCatalog,
) -> tuple[str, set[str]]:
    """Return ``(direct_paired_snippet, other_registered_authors_in_snippet)`` for an accession hit.

    Intentionally strict to avoid false positives on unrelated method citations in the same
    sentence (e.g. ``We normalized GSE223003 using Harmony (Korsunsky et al., 2019)``):
      1. Enclosing parenthetical/bracketed group ``(Dai et al., 2024; GSE223003)`` or
         ``(GSE223003, Dai et al. 2024)`` (narrowed to the ``;``-delimited subclause if
         multiple distinct accessions share the same parens).
      2. Immediately adjacent leading attribution: ``Dai et al. (2024) (GSE223003)`` or
         ``Dai et al., 2024 (GSE223003)`` or ``Dai et al. GSE223003``.
      3. Immediately adjacent trailing parenthetical/comma attribution: ``GSE223003 (Dai et al., 2024)``
         or ``GSE223003, Dai et al., 2024``.
    """
    snippets: list[str] = []

    enc = _enclosing_bracket_span(block_text, acc_start, acc_end)
    if enc is not None:
        es, ee = enc
        inner = block_text[es + 1 : ee - 1]
        other_accs = [
            m for m in reg_acc_re.finditer(inner)
            if _norm_acc(m.group(1)) != _norm_acc(block_text[acc_start:acc_end])
        ]
        if not other_accs:
            snippets.append(inner)
            # Also check attribution immediately preceding the opening paren:
            # e.g. `Dai et al. (2024) (GSE223003)` or `Dai et al. (2024; GSE223003)`.
            lead_window = block_text[max(0, es - 80) : es]
            m_lead = re.search(
                r"(?:" + _ET_AL_RE.pattern + r"|" + _TWO_AUTHOR_RE.pattern + r")[\s,;:\u2013\u2014-]*\Z",
                lead_window,
            )
            if m_lead:
                snippets.append(m_lead.group(0))
        else:
            # Multiple accessions share the same parens; only take the `;`-separated clause holding ours.
            rel_pos = acc_start - (es + 1)
            semi_before = inner.rfind(";", 0, rel_pos)
            semi_after = inner.find(";", rel_pos)
            sub_s = semi_before + 1 if semi_before >= 0 else 0
            sub_e = semi_after if semi_after >= 0 else len(inner)
            snippets.append(inner[sub_s:sub_e])
    else:
        # Not inside parens: check immediately adjacent leading attribution and trailing parenthetical/clause.
        lead_window = block_text[max(0, acc_start - 80) : acc_start]
        m_lead = re.search(
            r"(?:" + _ET_AL_RE.pattern + r"|" + _TWO_AUTHOR_RE.pattern + r")[\s,;:\u2013\u2014-]*\Z",
            lead_window,
        )
        if m_lead:
            snippets.append(m_lead.group(0))
        trail_window = block_text[acc_end : min(len(block_text), acc_end + 120)]
        # Trailing `(Author et al., 2024)` / `[Author et al., 2024]` directly after accession
        m_trail_paren = re.match(r"^\s*([(\[][^)\]]{2,100}[)\]])", trail_window)
        if m_trail_paren:
            snippets.append(m_trail_paren.group(1))
        else:
            # Trailing `, Author et al., 2024` directly after accession
            m_trail_direct = re.match(
                r"^[\s,;:\u2013\u2014-]*(?:" + _ET_AL_RE.pattern + r"|" + _TWO_AUTHOR_RE.pattern + r")",
                trail_window,
            )
            if m_trail_direct:
                snippets.append(m_trail_direct.group(0))

    combined = " ; ".join(snippets)
    other_authors: set[str] = set()
    for m in reg_acc_re.finditer(combined):
        other_rec = catalog.by_accession.get(_norm_acc(m.group(1)))
        if other_rec is not None and other_rec.citation is not None:
            other_authors.add(_norm_author(other_rec.citation["first_author"]))
    return combined, other_authors


def _check_markdown_text_against_catalog(
    text: str,
    catalog: _SourceCatalog,
    *,
    report_label: str,
    line_offset: int = 0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, set[str]]:
    """Run all 4 offline grounding rules on Markdown text.

    Returns ``(contradictions, unverified, checked_items, matched_accessions)``.
    """
    cite_spans, prose_segments, table_rows, struct_contras = _scan_markdown_for_metadata(
        text, line_offset=line_offset, report_label=report_label
    )
    contradictions: list[dict[str, Any]] = list(struct_contras)
    unverified: list[dict[str, Any]] = []
    matched_accs: set[str] = set()
    checked_items = 0

    # Rule 1: Explicit <!-- cite:<target> -->...<!-- /cite --> spans
    for span in cite_spans:
        checked_items += 1
        src = catalog.by_asset_id.get(span.target) or catalog.by_accession.get(_norm_acc(span.target))
        label = f"{report_label}:L{span.line}#{span.target}"
        if src is None:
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
        contradictions.extend(
            _check_snippet_against_source(
                span.snapshot,
                src,
                target_label=label,
                require_citation_present=True,
                extra={"report": report_label, "line": span.line},
            )
        )

    reg_acc_re = _build_registered_accession_regex(catalog)

    def _scan_unregistered_study_accessions(seg_text: str, seg_line: int) -> None:
        for m_pub in _PUBLIC_STUDY_ACCESSION_RE.finditer(seg_text):
            tok = m_pub.group(1)
            ntok = _norm_acc(tok)
            if ntok not in catalog.by_accession:
                ln_no = seg_line + seg_text.count("\n", 0, m_pub.start())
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

    def _check_local_pairings(chunk_text: str, chunk_start_ln: int) -> None:
        nonlocal checked_items
        if reg_acc_re is None:
            return
        for m_acc in reg_acc_re.finditer(chunk_text):
            rec = catalog.by_accession.get(_norm_acc(m_acc.group(1)))
            if rec is None:
                continue
            matched_accs.add(_norm_acc(rec.accession))
            ln_no = chunk_start_ln + chunk_text.count("\n", 0, m_acc.start())
            paired_snippet, other_authors = _extract_paired_context_for_accession(
                chunk_text, m_acc.start(), m_acc.end(), reg_acc_re, catalog
            )
            if paired_snippet.strip():
                checked_items += 1
                contradictions.extend(
                    _check_snippet_against_source(
                        paired_snippet,
                        rec,
                        target_label=f"{report_label}:L{ln_no}#{rec.accession}",
                        require_citation_present=False,
                        allow_other_registered_authors=other_authors,
                        extra={"report": report_label, "line": ln_no},
                    )
                )

    # Rule 3 & Rule 4 on non-table prose blocks
    for _seg_start, seg_line, seg_text in prose_segments:
        _scan_unregistered_study_accessions(seg_text, seg_line)
        _check_local_pairings(seg_text, seg_line)

    # Rule 3 & Rule 4 on GFM table rows (single-accession rows pair every cell in the row)
    for row_ln, row_text in table_rows:
        _scan_unregistered_study_accessions(row_text, row_ln)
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
            contradictions.extend(
                _check_snippet_against_source(
                    row_text,
                    rec,
                    target_label=f"{report_label}:L{row_ln}#{rec.accession}",
                    require_citation_present=False,
                    extra={"report": report_label, "line": row_ln},
                )
            )
        elif len(unique_recs) > 1:
            _check_local_pairings(row_text, row_ln)

    return contradictions, unverified, checked_items, matched_accs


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
    or when the repository has no ``data/metadata/*/source.json`` files and no
    explicit ``DataAsset.source_file`` declarations for ``claim``.
    """
    if not _claim_has_metadata_scope(claim):
        return [], {}, [], []
    explicit_sfs = _explicit_source_files_for_ledger(ledger, claim=claim)
    catalog = _load_source_catalog(
        repo_root,
        explicit_source_files=explicit_sfs,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )
    if not catalog.has_any_source_config:
        return [], {}, [], []

    contradictions: list[dict[str, Any]] = list(catalog.contradictions)
    unverified: list[dict[str, Any]] = list(catalog.unverified)
    matched_recs: dict[str, DatasetSourceRecord] = {}
    checked_items = 0

    # Rule 2: Ground claim's declared data_assets descriptions & caveats
    ledger_assets = getattr(ledger, "data_assets", None) or {}
    claim_asset_ids = list(getattr(claim, "data_assets", ()) or ())
    reg_acc_re = _build_registered_accession_regex(catalog)

    for aid in claim_asset_ids:
        asset = ledger_assets.get(aid)
        if asset is None:
            continue
        desc = str(getattr(asset, "description", "") or "")
        cav = str(getattr(asset, "caveat", "") or "")
        combined_text = "\n".join(t for t in (desc, cav) if t.strip())

        # Determine linked source.json record(s) for this data_asset
        linked_src: DatasetSourceRecord | None = None
        raw_sf = getattr(asset, "source_file", None)
        if isinstance(raw_sf, str) and raw_sf.strip():
            norm_sf = _normalize_repo_rel_posix(raw_sf)
            if norm_sf:
                linked_src = catalog.by_path.get(norm_sf)
        if linked_src is None:
            linked_src = catalog.by_asset_id.get(aid)
        if linked_src is None and reg_acc_re is not None and combined_text:
            hits = [
                catalog.by_accession[_norm_acc(m.group(1))]
                for m in reg_acc_re.finditer(combined_text)
                if _norm_acc(m.group(1)) in catalog.by_accession
            ]
            unique_hits = {r.accession: r for r in hits}
            if len(unique_hits) == 1:
                linked_src = next(iter(unique_hits.values()))

        if linked_src is not None:
            matched_recs[linked_src.accession] = linked_src
            if combined_text:
                checked_items += 1
                contradictions.extend(
                    _check_snippet_against_source(
                        combined_text,
                        linked_src,
                        target_label=f"data_asset:{aid}",
                        require_citation_present=False,
                        extra={"asset_id": aid},
                    )
                )

        # Also check for unregistered public study accessions in data_asset description/caveat.
        if combined_text:
            for m_pub in _PUBLIC_STUDY_ACCESSION_RE.finditer(combined_text):
                tok = m_pub.group(1)
                if _norm_acc(tok) not in catalog.by_accession:
                    unverified.append(
                        _issue(
                            "unverified",
                            "metadata_accession_unregistered",
                            f"data_asset:{aid}#{tok}",
                            (
                                f"data_asset {aid!r} mentions study accession {tok!r}, "
                                "which is not registered in any data/metadata/*/source.json"
                            ),
                            asset_id=aid,
                            accession=tok,
                        )
                    )

    # Rules 1, 3, 4: Ground anchored Markdown report section (or full report when unanchored)
    raw_report = getattr(claim, "report", None)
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
            if rep_err == "changed":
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
                    r_c, r_u, r_checked, r_accs = _check_markdown_text_against_catalog(
                        target_text,
                        catalog,
                        report_label=norm_report,
                        line_offset=line_offset,
                    )
                    contradictions.extend(r_c)
                    unverified.extend(r_u)
                    checked_items += r_checked
                    for nacc in r_accs:
                        rec = catalog.by_accession.get(nacc)
                        if rec is not None:
                            matched_recs[rec.accession] = rec

    contradictions = _dedup_issues(contradictions)
    unverified = _dedup_issues(unverified)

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
        "source_files": sorted(catalog.file_hashes.keys()),
        "matched_accessions": sorted(matched_recs.keys()),
        "checked_items": checked_items,
        "active_overrides": active_overrides,
        "status": b_status,
        "issues": contradictions + unverified,
    }
    return [binding_rec], catalog.file_hashes, contradictions, unverified


def collect_active_metadata_overrides(
    ledger: Any,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return active ``metadata_overrides`` from ``source.json`` files for ``plan-review`` context packs."""
    explicit_sfs = _explicit_source_files_for_ledger(ledger, claim=None)
    catalog = _load_source_catalog(repo_root, explicit_source_files=explicit_sfs)
    if not catalog.records:
        return []

    cmap = ledger.claim_map() if hasattr(ledger, "claim_map") else {}
    target_cids = list(claim_ids) if claim_ids is not None else sorted(cmap.keys())
    assets_to_claims: dict[str, list[str]] = {}
    for cid in target_cids:
        claim = cmap.get(cid)
        if claim is None:
            continue
        for aid in getattr(claim, "data_assets", ()) or ():
            assets_to_claims.setdefault(aid, []).append(cid)

    ledger_assets = getattr(ledger, "data_assets", None) or {}
    path_to_aids: dict[str, list[str]] = {}
    for aid, asset in ledger_assets.items():
        sf = getattr(asset, "source_file", None)
        if isinstance(sf, str) and sf.strip():
            norm = _normalize_repo_rel_posix(sf)
            if norm:
                path_to_aids.setdefault(norm, []).append(aid)

    out: list[dict[str, Any]] = []
    for rec in sorted(catalog.records, key=lambda r: (r.accession, r.path)):
        if not rec.metadata_overrides:
            continue
        related_aids: set[str] = set()
        if rec.asset_id:
            related_aids.add(rec.asset_id)
        for aid in path_to_aids.get(rec.path, ()):
            related_aids.add(aid)
        related_claims: list[str] = sorted(
            {cid for aid in related_aids for cid in assets_to_claims.get(aid, ())}
        )
        for ov in rec.metadata_overrides:
            entry: dict[str, Any] = {
                "accession": rec.accession,
                "asset_id": rec.asset_id,
                "source_file": rec.path,
                "claims": related_claims,
                "scope": ov["scope"],
                "upstream_label": ov["upstream_label"],
                "verified_label": ov["verified_label"],
                "evidence": ov["evidence"],
            }
            if "note" in ov:
                entry["note"] = ov["note"]
            out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Pure bibliographic parsers + optional online ingest-time resolver (`fetch`)
# ---------------------------------------------------------------------------


def parse_geo_soft_quick(soft_text: str) -> dict[str, Any]:
    """Parse GEO quick SOFT text for PubMed ID, BioProject secondary accession, and title."""
    pmids: list[str] = []
    secondary: list[str] = []
    title: str | None = None
    for raw_line in soft_text.splitlines():
        line = raw_line.strip()
        if line.startswith("!Series_title = ") and title is None:
            val = line[len("!Series_title = ") :].strip()
            if val:
                title = val
        elif line.startswith("!Series_pubmed_id = "):
            val = line[len("!Series_pubmed_id = ") :].strip()
            if _PMID_STRICT_RE.fullmatch(val) and val not in pmids:
                pmids.append(val)
        elif line.startswith("!Series_relation = "):
            for m in _PUBLIC_STUDY_ACCESSION_RE.finditer(line):
                tok = m.group(1)
                if tok not in secondary:
                    secondary.append(tok)
    return {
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
        soft_info = parse_geo_soft_quick(getter(geo_url))
        via_parts.append("geo_soft")
        for sec in soft_info["secondary_accessions"]:
            if _norm_acc(sec) != _norm_acc(acc) and sec not in secondary:
                secondary.append(sec)
        if resolved_pmid is None and soft_info["pmids"]:
            resolved_pmid = soft_info["pmids"][0]

    cit_merged: dict[str, Any] = {}
    if resolved_pmid is not None:
        pm_url = (
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?"
            + urllib.parse.urlencode({"db": "pubmed", "id": resolved_pmid, "retmode": "json"})
        )
        pm_doc = json.loads(getter(pm_url))
        pm_cit = parse_pubmed_esummary(pm_doc, resolved_pmid)
        cit_merged.update(pm_cit)
        via_parts.append("pubmed")
        if resolved_doi is None and pm_cit.get("doi"):
            resolved_doi = pm_cit["doi"]

    if resolved_doi is not None:
        cr_url = "https://api.crossref.org/works/" + urllib.parse.quote(resolved_doi, safe="")
        cr_doc = json.loads(getter(cr_url))
        cr_cit = parse_crossref_work(cr_doc)
        # Crossref gives structured family names and authoritative DOI/year; keep PubMed PMID if present.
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


def _cmd_validate(args: argparse.Namespace) -> int:
    repo_root = Path(os.path.abspath(args.repo)) if args.repo else Path.cwd().resolve()
    explicit: list[tuple[str, str]] = []
    if args.file:
        for raw_f in args.file:
            p = Path(raw_f)
            if p.is_absolute():
                try:
                    rel = p.relative_to(repo_root).as_posix()
                except ValueError:
                    print(f"dataset_source_check: {raw_f} is outside repo root {repo_root}", file=sys.stderr)
                    return 2
            else:
                rel = raw_f
            explicit.append(("cli", rel))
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

    if catalog.has_any_source_config:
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
            checked_files.append(norm)
            r_c, r_u, _cnt, _accs = _check_markdown_text_against_catalog(
                text, catalog, report_label=norm
            )
            contradictions.extend(r_c)
            unverified.extend(r_u)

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

    rendered = json.dumps(doc, indent=2, allow_nan=False) + "\n"
    if args.write:
        repo_root = Path(os.path.abspath(args.repo)) if args.repo else Path.cwd().resolve()
        target = Path(args.write)
        if not target.is_absolute():
            target = repo_root / target
        target = Path(os.path.abspath(target))
        try:
            mycelium_locks.preflight_target(target, root=repo_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            with mycelium_locks.durable_path_lock(target, root=repo_root):
                mycelium_locks.atomic_write_text(target, rendered, root=repo_root)
        except (mycelium_locks.LockError, OSError, ValueError) as exc:
            print(f"dataset_source_check: failed to write {target}: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {target}")
        return 0
    print(rendered, end="")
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
