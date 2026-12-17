"""Area and drawing traceability across documents, tags, and referenced &CR- documents."""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, List, Set, Tuple


def _norm_doc_code(code: str) -> str:
    return re.sub(r"\s+", "", code.strip()).upper()


def _chunked(items: List[str], size: int = 400) -> List[List[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def trace_area(
    conn: sqlite3.Connection,
    target: str,
    *,
    latest_only: bool = True,
    limit: int = 80,
) -> Dict[str, Any]:
    """Trace an area or drawing: matched files, contained tags + cross-doc links, and cited &CR- doc_refs."""
    needle = target.strip()
    pat = f"%{needle.upper()}%"
    latest_filter = "AND is_latest = 1" if latest_only else ""
    latest_f_filter = "AND f.is_latest = 1" if latest_only else ""

    matched_by = "path_or_doc_code"
    matched_files = conn.execute(
        f"""
        SELECT id, rel_path, ext, sha256, doc_code, rev, is_latest, pages, annots
        FROM files
        WHERE (UPPER(COALESCE(doc_code, '')) LIKE ? OR UPPER(rel_path) LIKE ?)
        {latest_filter}
        ORDER BY is_latest DESC, doc_code NULLS LAST, rel_path
        """,
        (pat, pat),
    ).fetchall()

    if not matched_files:
        matched_by = "entity"
        matched_files = conn.execute(
            f"""
            SELECT DISTINCT f.id, f.rel_path, f.ext, f.sha256, f.doc_code, f.rev, f.is_latest, f.pages, f.annots
            FROM files f
            JOIN entities e ON e.sha256 = f.sha256
            WHERE UPPER(e.value) LIKE ?
            {latest_f_filter}
            ORDER BY f.is_latest DESC, f.doc_code NULLS LAST, f.rel_path
            """,
            (pat,),
        ).fetchall()

    if not matched_files:
        return {
            "target": needle,
            "latestOnly": latest_only,
            "matchedBy": "none",
            "matchedFiles": [],
            "summary": {
                "matchedFilesCount": 0,
                "totalUniqueTags": 0,
                "tracedTagsCount": 0,
                "tagsWithCrossLinks": 0,
                "docRefsTotal": 0,
                "docRefsPresent": 0,
                "docRefsMissing": 0,
            },
            "missingDocRefs": [],
            "docRefs": [],
            "tags": [],
        }

    sha_to_files: Dict[str, List[sqlite3.Row]] = {}
    matched_rel_paths: Set[str] = set()
    for f in matched_files:
        sha_to_files.setdefault(f["sha256"], []).append(f)
        matched_rel_paths.add(f["rel_path"])
    matched_shas = sorted(sha_to_files.keys())

    # 1. Collect all inst_tag and cable_tag entities inside matched files
    tag_meta: Dict[str, Dict[str, Any]] = {}
    doc_ref_sources: Dict[str, Set[str]] = {}
    for sha_batch in _chunked(matched_shas):
        ph = ",".join("?" for _ in sha_batch)
        rows = conn.execute(
            f"""
            SELECT sha256, kind, value, location, page
            FROM entities
            WHERE sha256 IN ({ph})
              AND kind IN ('inst_tag', 'cable_tag', 'doc_ref')
            ORDER BY value, kind
            """,
            sha_batch,
        ).fetchall()
        for r in rows:
            src_paths = [mf["rel_path"] for mf in sha_to_files.get(r["sha256"], [])]
            if r["kind"] == "doc_ref":
                ref_val = re.sub(r"\s+", " ", r["value"].strip()).upper()
                doc_ref_sources.setdefault(ref_val, set()).update(src_paths)
            else:
                val = r["value"].strip().upper()
                entry = tag_meta.setdefault(
                    val,
                    {"tag": val, "kind": r["kind"], "matchedFiles": set(), "locations": []},
                )
                entry["matchedFiles"].update(src_paths)
                if len(entry["locations"]) < 5 and r["location"] not in entry["locations"]:
                    entry["locations"].append(r["location"])

    sorted_tags = sorted(tag_meta.keys())
    limited_tags = sorted_tags[: max(0, limit)]

    # 2. Cross-document lookup for each unique tag (up to limit)
    cross_links: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for tag_batch in _chunked(limited_tags):
        ph = ",".join("?" for _ in tag_batch)
        rows = conn.execute(
            f"""
            SELECT e.value, e.location, f.rel_path, f.doc_code, f.rev, f.ext
            FROM entities e
            JOIN files f ON f.sha256 = e.sha256
            WHERE e.value IN ({ph})
              AND e.kind IN ('inst_tag', 'cable_tag')
              {latest_f_filter}
            ORDER BY f.ext, f.rel_path, e.page
            """,
            tag_batch,
        ).fetchall()
        for r in rows:
            rp = r["rel_path"]
            if rp in matched_rel_paths:
                continue
            val = r["value"].strip().upper()
            by_file = cross_links.setdefault(val, {})
            doc_entry = by_file.setdefault(
                rp,
                {
                    "rel_path": rp,
                    "doc_code": r["doc_code"],
                    "rev": r["rev"],
                    "ext": r["ext"],
                    "locations": [],
                },
            )
            if r["location"] and r["location"] not in doc_entry["locations"] and len(doc_entry["locations"]) < 5:
                doc_entry["locations"].append(r["location"])

    traced_tags: List[Dict[str, Any]] = []
    tags_with_links = 0
    for val in limited_tags:
        info = tag_meta[val]
        other_docs = list(cross_links.get(val, {}).values())
        if other_docs:
            tags_with_links += 1
        traced_tags.append(
            {
                "tag": val,
                "kind": info["kind"],
                "foundInMatchedFiles": sorted(info["matchedFiles"]),
                "otherDocCount": len(other_docs),
                "otherDocs": other_docs,
            }
        )

    # 3. Check cited doc_ref (&CR-...) entities against files.doc_code
    doc_code_index: Dict[str, List[sqlite3.Row]] = {}
    for r in conn.execute(
        "SELECT rel_path, doc_code, rev, ext, is_latest FROM files WHERE doc_code IS NOT NULL ORDER BY is_latest DESC, rel_path"
    ).fetchall():
        doc_code_index.setdefault(_norm_doc_code(r["doc_code"]), []).append(r)

    doc_refs: List[Dict[str, Any]] = []
    for ref_val in sorted(doc_ref_sources.keys()):
        matches = doc_code_index.get(_norm_doc_code(ref_val), [])
        latest_files = [m["rel_path"] for m in matches if m["is_latest"] == 1]
        doc_refs.append(
            {
                "docRef": ref_val,
                "present": len(matches) > 0,
                "latestFiles": latest_files,
                "citedIn": sorted(doc_ref_sources[ref_val]),
            }
        )

    # Surface missing doc_refs first for fast triage
    doc_refs.sort(key=lambda d: (d["present"], d["docRef"]))
    missing_doc_refs = [d["docRef"] for d in doc_refs if not d["present"]]

    return {
        "target": needle,
        "latestOnly": latest_only,
        "matchedBy": matched_by,
        "matchedFiles": [
            {
                "rel_path": f["rel_path"],
                "doc_code": f["doc_code"],
                "rev": f["rev"],
                "ext": f["ext"],
                "is_latest": bool(f["is_latest"]),
            }
            for f in matched_files
        ],
        "summary": {
            "matchedFilesCount": len(matched_files),
            "totalUniqueTags": len(sorted_tags),
            "tracedTagsCount": len(traced_tags),
            "tagsWithCrossLinks": tags_with_links,
            "docRefsTotal": len(doc_refs),
            "docRefsPresent": len(doc_refs) - len(missing_doc_refs),
            "docRefsMissing": len(missing_doc_refs),
        },
        "missingDocRefs": missing_doc_refs,
        "docRefs": doc_refs,
        "tags": traced_tags,
    }
