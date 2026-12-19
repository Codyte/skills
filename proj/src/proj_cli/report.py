"""3-layer engineering project report engine: canonical IR -> md, csv, html (3-pane), json."""

from __future__ import annotations

import copy
import csv
import datetime
import html
import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import pymupdf

from .bom import audit_bom
from .hookup import build_hookup_audit
from .paths import long_path, strip_long_path
from .profiles import (
    classify_doc_role,
    decode_tag_meaning,
    extract_doc_title,
    load_profile,
    normalize_tag_key,
)
from .quantities import aggregate_quantities, extract_cable_tag_catalog

SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "INFO": 3}
CRITICAL_DOC_PRIORITY_RE = re.compile(r"-(?:LB|LC|ZH|ZK)\b", re.IGNORECASE)


def _norm_doc_code(code: str) -> str:
    return re.sub(r"\s+", "", code.strip()).upper()


def _chunked(items: List[str], size: int = 400) -> List[List[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _to_file_uri(abs_path: str, page: Optional[int] = None) -> str:
    clean = strip_long_path(os.path.abspath(abs_path))
    uri = Path(clean).as_uri()
    if page is not None and clean.lower().endswith(".pdf"):
        uri = f"{uri}#page={page}"
    return uri


def _pick_display_tag(variants: Set[str]) -> str:
    return sorted(variants, key=lambda v: (0 if "-" in v else 1, -len(v), v))[0]


def _build_doc_title_maps(conn: sqlite3.Connection) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Build docTitleMap across ALL files + Master Document Lists (-LD, including _old) + per-rel_path titles."""
    by_code_best: Dict[str, Tuple[Tuple[int, int, int, int], str]] = {}
    by_rel: Dict[str, str] = {}

    # 1. Load official document descriptions from Master Document Lists (-LD, including is_old=1)
    ld_titles: Dict[str, str] = {}
    ld_files = conn.execute(
        "SELECT sha256, is_latest FROM files "
        "WHERE ext IN ('.xlsx', '.xlsm') AND (UPPER(COALESCE(doc_code, '')) LIKE '%-LD %' OR UPPER(rel_path) LIKE '%-LD %') "
        "ORDER BY is_latest DESC, rev_num DESC"
    ).fetchall()
    ld_status_skip = {"IFC", "IFA", "IFR", "IFI", "IFD", "IFB", "EMISSAO", "REV", "STATUS", "DESCRIÇÃO", "DESCRICAO", "TITLE", "TÍTULO"}
    for ldf in ld_files:
        for ch in conn.execute(
            "SELECT text FROM chunks WHERE sha256 = ? AND kind = 'xlsx_row'",
            (ldf["sha256"],),
        ).fetchall():
            parts = [p.strip() for p in (ch["text"] or "").split(" | ")]
            if len(parts) < 2:
                continue
            raw_code = parts[0]
            if not re.search(r"&CR-", raw_code, re.IGNORECASE):
                continue
            desc = re.sub(r"\s+", " ", parts[1]).strip()
            if len(desc) < 5 or desc.upper() in ld_status_skip or re.match(r"^\d+(?:[.,/\-]\d+)*$", desc):
                continue
            clean_code = re.sub(r"\s*\((?:PT|EN|ES)\)\s*$", "", raw_code, flags=re.IGNORECASE).strip()
            nk = _norm_doc_code(clean_code)
            if nk:
                ld_titles.setdefault(nk, desc)
            no_area = re.sub(r"\(\d+\)-?", "", clean_code).strip()
            nk2 = _norm_doc_code(no_area)
            if nk2 and nk2 != nk:
                ld_titles.setdefault(nk2, desc)

    rows = conn.execute("SELECT rel_path, doc_code, is_latest FROM files").fetchall()
    for r in rows:
        rp = r["rel_path"]
        dc = r["doc_code"]
        ld_t = ld_titles.get(_norm_doc_code(dc)) if dc else None
        title = ld_t or extract_doc_title(rp, dc)
        by_rel[rp] = title
        if dc and title:
            fname = os.path.basename(rp.replace("\\", "/"))
            has_sep = 1 if " - " in fname else 0
            is_distinct = 1 if _norm_doc_code(title) != _norm_doc_code(dc) else 0
            score = (1 if ld_t else 0, has_sep, is_distinct, int(r["is_latest"] or 0), len(title))
            key = _norm_doc_code(dc)
            prev = by_code_best.get(key)
            if prev is None or score > prev[0]:
                by_code_best[key] = (score, title)

    doc_title_map = {k: v[1] for k, v in by_code_best.items()}
    for k, v in ld_titles.items():
        doc_title_map[k] = v
    return doc_title_map, by_rel


def _resolve_layout_annot_sha(
    conn: sqlite3.Connection,
    area_sha: str,
    doc_code: Optional[str],
    pages: Optional[int],
) -> Tuple[str, Optional[str], Optional[str]]:
    """Return (annot_sha, fallback_rel_path, fallback_rev) inheriting SHX annots from prior rev if 0-annot."""
    cnt = conn.execute(
        "SELECT COUNT(*) FROM chunks WHERE sha256 = ? AND kind = 'pdf_annot' AND bbox IS NOT NULL",
        (area_sha,),
    ).fetchone()[0]
    if cnt > 0 or not doc_code:
        return area_sha, None, None
    row = conn.execute(
        "SELECT sha256, rel_path, rev_num, pages, annots FROM files "
        "WHERE ext = '.pdf' AND doc_code = ? AND annots > 0 AND sha256 != ? "
        "ORDER BY (pages = ?) DESC, rev_num DESC, annots DESC LIMIT 1",
        (doc_code, area_sha, int(pages or 0)),
    ).fetchone()
    if not row:
        return area_sha, None, None
    rev_str = str(row["rev_num"]) if row["rev_num"] is not None else "anterior"
    return row["sha256"], row["rel_path"], rev_str


def _discover_catalog_path(
    conn: sqlite3.Connection,
    proj_dir: str,
    profile: Dict[str, Any],
) -> Optional[str]:
    rows = conn.execute(
        "SELECT rel_path, ext, doc_code, rev_num, emissao_rank, source_rank, is_latest "
        "FROM files WHERE is_old = 0"
    ).fetchall()
    ext_rank = {".xlsm": 3, ".xlsx": 2, ".pdf": 1}
    candidates: List[Tuple[Tuple[int, int, int, int, float, int], str]] = []
    for r in rows:
        role = classify_doc_role(r["rel_path"], r["doc_code"], r["ext"], profile)
        if role != "catalog":
            continue
        full = os.path.join(proj_dir, r["rel_path"])
        if not os.path.exists(long_path(full)):
            continue
        score = (
            int(r["is_latest"]),
            ext_rank.get(r["ext"].lower(), 0),
            1 if "7002" in (r["doc_code"] or r["rel_path"]) else 0,
            int(r["source_rank"] or 0),
            float(r["rev_num"] if r["rev_num"] is not None else -1.0),
            int(r["emissao_rank"] or 0),
        )
        candidates.append((score, full))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return strip_long_path(os.path.abspath(candidates[0][1]))


def build_report_model(
    conn: sqlite3.Connection,
    *,
    profile_name: str = "auto",
    scope: Optional[str] = None,
    memorial_path: Optional[str] = None,
    latest_only: bool = True,
    max_tags: int = 2000,
) -> Dict[str, Any]:
    """Build the canonical Intermediate Representation (IR) for any indexed project."""
    profile = load_profile(profile_name, conn)
    profile_used = str(profile.get("name", "generic"))

    meta_row = conn.execute("SELECT value FROM meta WHERE key='project_dir'").fetchone()
    proj_dir = strip_long_path(meta_row["value"]) if meta_row and meta_row["value"] else os.getcwd()

    doc_title_map, rel_title_map = _build_doc_title_maps(conn)

    where = ["1=1"]
    params: List[Any] = []
    if latest_only:
        where.append("is_latest = 1")
    if scope:
        where.append("LOWER(rel_path) LIKE ?")
        params.append(f"%{scope.lower()}%")

    scoped_files = conn.execute(
        f"SELECT id, rel_path, ext, sha256, doc_code, rev, is_latest, pages, annots "
        f"FROM files WHERE {' AND '.join(where)} ORDER BY rel_path",
        params,
    ).fetchall()

    role_counts: Dict[str, int] = {}
    file_info_by_rel: Dict[str, Dict[str, Any]] = {}
    sha_to_rels: Dict[str, List[str]] = {}
    latest_count = 0

    for f in scoped_files:
        rp = f["rel_path"]
        dc = f["doc_code"]
        role = classify_doc_role(rp, dc, f["ext"], profile)
        role_counts[role] = role_counts.get(role, 0) + 1
        if f["is_latest"] == 1:
            latest_count += 1
        label = dc or os.path.basename(rp)
        title = (doc_title_map.get(_norm_doc_code(dc)) if dc else None) or rel_title_map.get(rp) or label
        file_info_by_rel[rp] = {
            "rel_path": rp,
            "abs_path": strip_long_path(os.path.abspath(os.path.join(proj_dir, rp))),
            "fileUri": _to_file_uri(os.path.join(proj_dir, rp)),
            "doc_code": dc,
            "doc_title": title,
            "label": label,
            "role": role,
            "ext": f["ext"],
            "rev": f["rev"],
        }
        sha_to_rels.setdefault(f["sha256"], []).append(rp)

    dup_where = ["1=1"]
    dup_params: List[Any] = []
    if scope:
        dup_where.append("LOWER(rel_path) LIKE ?")
        dup_params.append(f"%{scope.lower()}%")
    dup_groups_count = conn.execute(
        f"SELECT COUNT(*) FROM (SELECT sha256 FROM files WHERE {' AND '.join(dup_where)} GROUP BY sha256 HAVING COUNT(*) > 1)",
        dup_params,
    ).fetchone()[0]

    resolved_memorial = (
        strip_long_path(os.path.abspath(memorial_path))
        if memorial_path
        else _discover_catalog_path(conn, proj_dir, profile)
    )

    doc_links: Dict[str, Dict[str, Any]] = {}
    ext_link_prio = {".pdf": 0, ".xlsm": 1, ".xlsx": 2, ".docx": 3, ".dwg": 4}
    link_where = "WHERE is_latest = 1" if latest_only else ""
    for lr in conn.execute(
        f"SELECT rel_path, ext, doc_code FROM files {link_where} ORDER BY rel_path"
    ).fetchall():
        rp = lr["rel_path"]
        dc = lr["doc_code"]
        ckey = re.sub(r"\s+", " ", dc.strip()).upper() if dc and dc.strip() else rp
        title = (doc_title_map.get(_norm_doc_code(dc)) if dc else None) or rel_title_map.get(rp) or (dc or os.path.basename(rp))
        abs_lp = strip_long_path(os.path.abspath(os.path.join(proj_dir, rp)))
        entry = {
            "rel_path": rp,
            "absPath": abs_lp,
            "doc_code": dc,
            "doc_title": title,
            "fileUri": _to_file_uri(abs_lp),
            "_prio": ext_link_prio.get(lr["ext"].lower(), 9),
        }
        prev_l = doc_links.get(ckey)
        if prev_l is None or entry["_prio"] < prev_l["_prio"]:
            doc_links[ckey] = entry
        doc_links.setdefault(rp, entry)
    for v in doc_links.values():
        v.pop("_prio", None)

    catalog_audit: Optional[Dict[str, Any]] = None
    if resolved_memorial and os.path.exists(long_path(resolved_memorial)):
        catalog_audit = audit_bom(conn, resolved_memorial, scope=scope, latest_only=latest_only)
        catalog_audit["docLinks"] = doc_links
        # Attach fileUris to BOM audit entries for one-click opening in HTML inspector
        for section in ("missingFromMemorial", "matchedInLCs"):
            for item in catalog_audit.get(section, []):
                item["fileLinks"] = [
                    {
                        "rel_path": rp,
                        "absPath": strip_long_path(os.path.abspath(os.path.join(proj_dir, rp))),
                        "doc_code": file_info_by_rel.get(rp, {}).get("doc_code"),
                        "doc_title": file_info_by_rel.get(rp, {}).get("doc_title") or os.path.basename(rp),
                        "fileUri": _to_file_uri(os.path.join(proj_dir, rp)),
                    }
                    for rp in item.get("files", [])
                ]

    known_doc_codes: Set[str] = {
        _norm_doc_code(r["doc_code"])
        for r in conn.execute("SELECT DISTINCT doc_code FROM files WHERE doc_code IS NOT NULL").fetchall()
    }

    scoped_shas = sorted(sha_to_rels.keys())
    doc_ref_citations: Dict[str, Set[str]] = {}
    # Group inst_tag occurrences by normalized key (merging ES-8307 and ES8307)
    tag_groups: Dict[str, Dict[str, Any]] = {}

    for sha_batch in _chunked(scoped_shas):
        ph = ",".join("?" for _ in sha_batch)
        rows = conn.execute(
            f"SELECT sha256, kind, value, location, page, bbox "
            f"FROM entities WHERE sha256 IN ({ph}) AND kind IN ('doc_ref', 'inst_tag')",
            sha_batch,
        ).fetchall()
        for r in rows:
            rels = sha_to_rels.get(r["sha256"], [])
            if r["kind"] == "doc_ref":
                ref_val = re.sub(r"\s+", " ", r["value"].strip()).upper()
                doc_ref_citations.setdefault(ref_val, set()).update(rels)
            elif r["kind"] == "inst_tag":
                raw_val = r["value"].strip().upper()
                nkey = normalize_tag_key(raw_val)
                if not nkey:
                    continue
                grp = tag_groups.setdefault(
                    nkey,
                    {
                        "variants": set(),
                        "rels": set(),
                        "occ": [],  # (sha256, rel_path, location, page, bbox)
                    },
                )
                grp["variants"].add(raw_val)
                grp["rels"].update(rels)
                for rp in rels:
                    grp["occ"].append((r["sha256"], rp, r["location"], r["page"], r["bbox"]))

    missing_doc_refs: List[Dict[str, Any]] = []
    for ref_val, cited_set in doc_ref_citations.items():
        if _norm_doc_code(ref_val) not in known_doc_codes:
            sorted_cited = sorted(cited_set)
            missing_doc_refs.append(
                {
                    "docRef": ref_val,
                    "doc_title": doc_title_map.get(_norm_doc_code(ref_val), ""),
                    "citationCount": len(sorted_cited),
                    "citedIn": sorted_cited,
                    "citedInLinks": [
                        {
                            "rel_path": rp,
                            "absPath": strip_long_path(os.path.abspath(os.path.join(proj_dir, rp))),
                            "doc_code": file_info_by_rel.get(rp, {}).get("doc_code"),
                            "doc_title": file_info_by_rel.get(rp, {}).get("doc_title") or os.path.basename(rp),
                            "fileUri": _to_file_uri(os.path.join(proj_dir, rp)),
                        }
                        for rp in sorted_cited
                    ],
                }
            )
    missing_doc_refs.sort(
        key=lambda d: (
            0 if CRITICAL_DOC_PRIORITY_RE.search(d["docRef"]) else 1,
            -d["citationCount"],
            d["docRef"],
        )
    )

    # First pass over normalized tag groups -> build trace rows & sort
    all_tag_rows: List[Tuple[str, Dict[str, Any]]] = []
    for nkey, grp in tag_groups.items():
        display_tag = _pick_display_tag(grp["variants"])
        aliases = sorted(grp["variants"]) if len(grp["variants"]) > 1 else []
        areas: Set[str] = set()
        area_rels: Set[str] = set()
        cable_lists: Set[str] = set()
        typicals: Set[str] = set()
        other_docs: Set[str] = set()
        roles_present: Set[str] = set()
        canon_docs: Set[str] = set()

        for rp in grp["rels"]:
            info = file_info_by_rel[rp]
            role = info["role"]
            lbl = info["label"]
            canon_key = re.sub(r"\s+", " ", info["doc_code"].strip()).upper() if info["doc_code"] else rp
            canon_docs.add(canon_key)
            roles_present.add(role)
            if role == "layout":
                areas.add(lbl)
                area_rels.add(rp)
            elif role == "cable_list":
                cable_lists.add(lbl)
            elif role == "typical":
                typicals.add(lbl)
            else:
                other_docs.add(lbl)

        if len(roles_present) >= 2:
            status = "OK"
        elif roles_present == {"layout"}:
            status = "LAYOUT_ONLY"
        elif roles_present == {"cable_list"}:
            status = "LIST_ONLY"
        else:
            status = "SINGLE_DOC"

        sorted_areas = sorted(areas)
        row = {
            "tag": display_tag,
            "normKey": nkey,
            "aliases": aliases,
            "meaning": decode_tag_meaning(display_tag),
            "areas": sorted_areas,
            "overlapLayouts": sorted_areas if len(sorted_areas) > 1 else [],
            "areaRels": sorted(area_rels),
            "cableLists": sorted(cable_lists),
            "typicals": sorted(typicals),
            "otherDocs": sorted(other_docs),
            "docCount": len(canon_docs),
            "status": status,
            "evidences": [],
        }
        all_tag_rows.append((nkey, row))

    all_tag_rows.sort(key=lambda item: (0 if item[1]["areas"] else 1, -item[1]["docCount"], item[1]["tag"]))
    kept_items = all_tag_rows[: max(0, max_tags)]

    # Second pass: load chunk snippets ONLY for kept tags' shas & attach up to 10 evidences each
    needed_shas = sorted(
        {occ[0] for nkey, _ in kept_items for occ in tag_groups[nkey]["occ"]}
    )
    chunk_by_bbox: Dict[Tuple[str, str, str], str] = {}
    chunk_by_loc: Dict[Tuple[str, str], str] = {}
    for sha_batch in _chunked(needed_shas):
        ph = ",".join("?" for _ in sha_batch)
        crows = conn.execute(
            f"SELECT sha256, location, bbox, substr(text, 1, 240) AS snippet "
            f"FROM chunks WHERE sha256 IN ({ph})",
            sha_batch,
        ).fetchall()
        for cr in crows:
            snip = re.sub(r"\s+", " ", (cr["snippet"] or "")).strip()
            if cr["bbox"]:
                chunk_by_bbox.setdefault((cr["sha256"], cr["location"], cr["bbox"]), snip)
            chunk_by_loc.setdefault((cr["sha256"], cr["location"]), snip)

    role_ev_priority = {"layout": 0, "cable_list": 1, "typical": 2, "pid": 3, "datasheet": 4}
    trace_matrix: List[Dict[str, Any]] = []
    for nkey, row in kept_items:
        occs = tag_groups[nkey]["occ"]
        # Deduplicate occurrences by (rel_path, location, bbox) and prioritize bbox + key roles
        seen_occ: Set[Tuple[str, str, Optional[str]]] = set()
        unique_occs = []
        for sha, rp, loc, page, bbox in occs:
            k = (rp, loc, bbox)
            if k in seen_occ:
                continue
            seen_occ.add(k)
            info = file_info_by_rel[rp]
            unique_occs.append((
                0 if bbox else 1,
                role_ev_priority.get(info["role"], 9),
                rp,
                page or 0,
                sha,
                loc,
                page,
                bbox,
            ))
        unique_occs.sort()

        evidences: List[Dict[str, Any]] = []
        for _, _, rp, _, sha, loc, page, bbox in unique_occs[:10]:
            info = file_info_by_rel[rp]
            snip = (
                chunk_by_bbox.get((sha, loc, bbox)) if bbox else None
            ) or chunk_by_loc.get((sha, loc), "")
            evidences.append(
                {
                    "rel_path": rp,
                    "absPath": info["abs_path"],
                    "fileUri": _to_file_uri(info["abs_path"], page=page),
                    "doc_code": info["doc_code"],
                    "doc_title": info["doc_title"],
                    "role": info["role"],
                    "location": loc,
                    "page": page,
                    "bbox": bbox,
                    "snippet": snip[:240],
                }
            )
        row["evidences"] = evidences
        trace_matrix.append(row)

    # Build areasSummary grouped by canonical layout document (dedup .pdf + .dwg of same doc_code)
    tags_by_area_canon: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for _, row in all_tag_rows:
        for arp in row["areaRels"]:
            ainfo = file_info_by_rel[arp]
            ckey = re.sub(r"\s+", " ", ainfo["doc_code"].strip()).upper() if ainfo["doc_code"] else arp
            tags_by_area_canon.setdefault(ckey, {})[row["tag"]] = {
                "tag": row["tag"],
                "status": row["status"],
                "meaning": row["meaning"],
                "docCount": row["docCount"],
            }

    layout_best_by_canon: Dict[str, Tuple[int, str, Dict[str, Any]]] = {}
    for rp, info in file_info_by_rel.items():
        if info["role"] != "layout":
            continue
        ckey = re.sub(r"\s+", " ", info["doc_code"].strip()).upper() if info["doc_code"] else rp
        prio = 0 if info["ext"].lower() == ".pdf" else 1
        prev = layout_best_by_canon.get(ckey)
        if prev is None or (prio, rp) < (prev[0], prev[1]):
            layout_best_by_canon[ckey] = (prio, rp, info)

    areas_summary: List[Dict[str, Any]] = []
    for ckey, (_, rp, info) in sorted(layout_best_by_canon.items(), key=lambda kv: (kv[1][2]["doc_code"] or "", kv[0])):
        area_tags = sorted(
            tags_by_area_canon.get(ckey, {}).values(),
            key=lambda t: (0 if t["status"] == "LAYOUT_ONLY" else 1, t["tag"]),
        )
        ok_cnt = sum(1 for t in area_tags if t["status"] == "OK")
        orphan_cnt = sum(1 for t in area_tags if t["status"] == "LAYOUT_ONLY")
        areas_summary.append(
            {
                "doc_code": info["doc_code"] or info["label"],
                "doc_title": info["doc_title"],
                "rel_path": rp,
                "absPath": info["abs_path"],
                "fileUri": info["fileUri"],
                "tagCount": len(area_tags),
                "okCount": ok_cnt,
                "orphanCount": orphan_cnt,
                "tags": area_tags,
            }
        )

    # Strip internal areaRels helper key from serialized traceMatrix
    for row in trace_matrix:
        row.pop("areaRels", None)

    # Build deterministic findings
    findings: List[Dict[str, Any]] = []
    for ref in missing_doc_refs:
        findings.append(
            {
                "severity": "CRITICAL",
                "category": "MISSING_DOC_REF",
                "code": ref["docRef"],
                "count": ref["citationCount"],
                "title": f"Missing referenced document {ref['docRef']}",
                "detail": f"Cited in {ref['citationCount']} file(s): {', '.join(ref['citedIn'][:4])}",
                "samples": ref["citedIn"][:6],
            }
        )

    if catalog_audit:
        for item in catalog_audit.get("missingFromMemorial", []):
            findings.append(
                {
                    "severity": "HIGH",
                    "category": "MISSING_FROM_CATALOG",
                    "code": item["codigo"],
                    "count": item["occurrences"],
                    "title": f"Material/cable code {item['codigo']} missing from catalog",
                    "detail": f"{item['occurrences']} occurrence(s) across {len(item['files'])} spreadsheet(s)",
                    "samples": item.get("sampleTags", [])[:6],
                }
            )
        dups_in_mem = catalog_audit.get("memorial", {}).get("duplicateCodesInMemorial", {})
        for code, cnt in sorted(dups_in_mem.items()):
            findings.append(
                {
                    "severity": "MEDIUM",
                    "category": "DUPLICATE_IN_CATALOG",
                    "code": code,
                    "count": cnt,
                    "title": f"Duplicate code {code} inside catalog ({cnt}x)",
                    "detail": f"Appears {cnt} times in Memorial/Catalog",
                    "samples": [],
                }
            )

    layout_only_tags = [row["tag"] for _, row in all_tag_rows if row["status"] == "LAYOUT_ONLY"]
    if layout_only_tags:
        findings.append(
            {
                "severity": "MEDIUM",
                "category": "ORPHAN_LAYOUT_TAGS",
                "code": "LAYOUT_ONLY",
                "count": len(layout_only_tags),
                "title": f"{len(layout_only_tags)} tag(s) appear on layout drawings without cable list or typical link",
                "detail": f"Sample orphan tags: {', '.join(layout_only_tags[:8])}",
                "samples": layout_only_tags[:12],
            }
        )

    if catalog_audit:
        scope_labels = catalog_audit.get("scopeLabels") or {}
        if scope_labels:
            top_lbls = ", ".join(f"{k} ({v})" for k, v in list(scope_labels.items())[:5])
            findings.append(
                {
                    "severity": "INFO",
                    "category": "SCOPE_BREAKDOWN",
                    "code": "SCOPE_LABELS",
                    "count": sum(scope_labels.values()),
                    "title": f"{sum(scope_labels.values())} supplier/scope label cell(s) excluded from missing BOM",
                    "detail": top_lbls,
                    "samples": list(scope_labels.keys())[:8],
                }
            )
        unused_cnt = catalog_audit.get("summary", {}).get("memorialCodesUnusedInScope", 0)
        if unused_cnt > 0:
            findings.append(
                {
                    "severity": "INFO",
                    "category": "UNUSED_CATALOG_CODES",
                    "code": "UNUSED_CATALOG",
                    "count": unused_cnt,
                    "title": f"{unused_cnt} catalog code(s) not referenced in scoped documents",
                    "detail": f"Scope: {scope or 'ALL'}",
                    "samples": [],
                }
            )

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), -int(f.get("count", 0)), f["code"]))

    sev_counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "INFO": 0}
    for f in findings:
        if f["severity"] in sev_counts:
            sev_counts[f["severity"]] += 1

    mem_items_for_qty = (catalog_audit.get("catalogItems") if catalog_audit else None) or []
    missing_for_qty = (catalog_audit.get("missingFromMemorial") if catalog_audit else None) or []
    quantified_bom = aggregate_quantities(
        conn,
        mem_items_for_qty,
        missing_for_qty,
        profile_name=profile_name,
        scope=scope,
        latest_only=latest_only,
    )

    for qb in quantified_bom:
        for src in qb.get("sources", []):
            if src.get("rel_path") and not src.get("absPath"):
                src["absPath"] = strip_long_path(os.path.abspath(os.path.join(proj_dir, src["rel_path"])))

    # Match authoritative Cable List TAG_CABO circuits against pdf_annot on layout PDFs (areasSummary)
    cable_catalog = extract_cable_tag_catalog(
        conn,
        proj_dir,
        profile_name=profile_name,
        scope=scope,
        latest_only=latest_only,
    )
    cable_traces: List[Dict[str, Any]] = []
    if cable_catalog and areas_summary:
        inst_tags_upper: Set[str] = set()
        for tr in trace_matrix:
            inst_tags_upper.add(tr["tag"].upper())
            for al in tr.get("aliases") or []:
                inst_tags_upper.add(al.upper())
        inst_compact_upper: Set[str] = {t.replace("-", "") for t in inst_tags_upper}

        # Secondary hyphen-stripped index for unambiguous variants (e.g. PET-3 <-> PET3)
        compact_to_canon: Dict[str, Optional[str]] = {}
        for k in cable_catalog.keys():
            ck = k.replace("-", "")
            if len(ck) >= 4:
                if ck not in compact_to_canon:
                    compact_to_canon[ck] = k
                elif compact_to_canon[ck] != k:
                    compact_to_canon[ck] = None

        area_sha_map: Dict[str, List[Tuple[str, str]]] = {}
        area_rps = [a["rel_path"] for a in areas_summary if a.get("rel_path", "").lower().endswith(".pdf")]
        for rp_batch in _chunked(area_rps):
            ph = ",".join("?" for _ in rp_batch)
            for fr in conn.execute(
                f"SELECT rel_path, sha256, doc_code, pages FROM files WHERE rel_path IN ({ph})",
                rp_batch,
            ).fetchall():
                dc_val = fr["doc_code"] or os.path.basename(fr["rel_path"])
                annot_sha, _fb_rp, _fb_rev = _resolve_layout_annot_sha(conn, fr["sha256"], fr["doc_code"], fr["pages"])
                area_sha_map.setdefault(annot_sha, []).append((fr["rel_path"], dc_val))

        cable_ev_map: Dict[str, Dict[str, Any]] = {}
        strict_ctok_re = re.compile(r"(?<![A-Z0-9\-/])([A-Z0-9][A-Z0-9\-\./\(\)]{2,28})(?![A-Z0-9\-/])")
        for sha_batch in _chunked(sorted(area_sha_map.keys())):
            ph = ",".join("?" for _ in sha_batch)
            crows = conn.execute(
                f"SELECT sha256, page, location, bbox, text FROM chunks "
                f"WHERE sha256 IN ({ph}) AND kind = 'pdf_annot' AND bbox IS NOT NULL",
                sha_batch,
            ).fetchall()
            for cr in crows:
                txt = (cr["text"] or "").strip().upper()
                if not txt or not cr["page"]:
                    continue
                tokens = set(strict_ctok_re.findall(txt))
                if len(txt) >= 3:
                    tokens.add(txt)
                matched_set: Set[str] = set()
                for tok in tokens:
                    if tok in inst_tags_upper:
                        continue
                    if tok in cable_catalog:
                        matched_set.add(tok)
                        continue
                    ck = tok.replace("-", "")
                    if len(ck) >= 4 and ck not in inst_compact_upper:
                        canon = compact_to_canon.get(ck)
                        if canon and canon not in inst_tags_upper:
                            matched_set.add(canon)
                if not matched_set:
                    continue
                matched = sorted(matched_set)
                pg = int(cr["page"])
                for rp, dc in area_sha_map.get(cr["sha256"], []):
                    abs_pdf = strip_long_path(os.path.abspath(os.path.join(proj_dir, rp)))
                    furi = _to_file_uri(abs_pdf, page=pg)
                    for tok in matched:
                        rec = cable_ev_map.setdefault(tok, {"areas": set(), "evidences": [], "seen": set()})
                        rec["areas"].add(dc)
                        ek = (rp, pg, cr["bbox"])
                        if ek not in rec["seen"]:
                            rec["seen"].add(ek)
                            rec["evidences"].append(
                                {
                                    "doc_code": dc,
                                    "rel_path": rp,
                                    "page": pg,
                                    "location": cr["location"] or f"p.{pg}:annot",
                                    "bbox": cr["bbox"],
                                    "fileUri": furi,
                                }
                            )

        for tag in sorted(cable_ev_map.keys()):
            cat_e = cable_catalog[tag]
            ev_e = cable_ev_map[tag]
            cable_traces.append(
                {
                    "tag": tag,
                    "totalMeters": round(float(cat_e["totalMeters"]), 3),
                    "cableCodes": sorted(cat_e["cableCodes"]),
                    "cableLists": cat_e["cableLists"][:12],
                    "areas": sorted(ev_e["areas"]),
                    "evidences": ev_e["evidences"],
                }
            )

    bom_summary = catalog_audit["summary"] if catalog_audit else {}
    metrics = {
        "scopedFiles": len(scoped_files),
        "latestFiles": latest_count,
        "duplicateGroups": dup_groups_count,
        "missingDocRefs": len(missing_doc_refs),
        "lcCodesMatched": bom_summary.get("lcCodesMatchedInMemorial", 0),
        "lcCodesMissing": bom_summary.get("lcCodesMissingFromMemorial", 0),
        "scopeLabelOccurrences": bom_summary.get("scopeLabelOccurrences", 0),
        "quantifiedItemsCount": sum(1 for q in quantified_bom if q["totalQty"] > 0),
        "quantifiedWithoutMemorialCount": sum(1 for q in quantified_bom if q["status"] == "QUANTIFICADO_SEM_MEMORIAL"),
        "totalInstTags": len(all_tag_rows),
        "tracedTags": len(trace_matrix),
        "tagsOk": sum(1 for _, r in all_tag_rows if r["status"] == "OK"),
        "tagsLayoutOnly": len(layout_only_tags),
        "areasCount": len(areas_summary),
        "findingsCritical": sev_counts["CRITICAL"],
        "findingsHigh": sev_counts["HIGH"],
        "findingsMedium": sev_counts["MEDIUM"],
        "findingsInfo": sev_counts["INFO"],
        "findingsTotal": len(findings),
    }

    hookup_audit = build_hookup_audit(conn, proj_dir)

    return {
        "meta": {
            "projectDir": proj_dir,
            "projectName": os.path.basename(proj_dir.rstrip("\\/")) or proj_dir,
            "generatedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "profileUsed": profile_used,
            "scope": scope or "ALL",
            "latestOnly": latest_only,
            "memorialPath": resolved_memorial,
            "memorialRelPath": _compute_memorial_rel_path(proj_dir, resolved_memorial),
            "memorialUri": _to_file_uri(resolved_memorial) if resolved_memorial else None,
        },
        "metrics": metrics,
        "inventory": {
            "roleCounts": dict(sorted(role_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
            "latestFilesCount": latest_count,
            "duplicateGroupsCount": dup_groups_count,
            "missingDocRefs": missing_doc_refs,
        },
        "areasSummary": areas_summary,
        "catalogAudit": catalog_audit,
        "quantifiedBom": quantified_bom,
        "traceMatrix": trace_matrix,
        "cableTraces": cable_traces,
        "findings": findings,
        "hookupAudit": hookup_audit,
    }


def _compute_rel_prefix(proj_dir: str, out_dir: str) -> str:
    """Return POSIX relative path from out_dir to proj_dir (or '' if cross-drive)."""
    if not proj_dir or not out_dir:
        return ""
    try:
        return os.path.relpath(
            strip_long_path(os.path.abspath(proj_dir)),
            strip_long_path(os.path.abspath(out_dir)),
        ).replace("\\", "/")
    except ValueError:
        return ""


def _compute_memorial_rel_path(proj_dir: str, memorial_path: Optional[str]) -> Optional[str]:
    """Return POSIX relative path from proj_dir to memorial_path when inside proj_dir."""
    if not proj_dir or not memorial_path:
        return None
    p_norm = os.path.normcase(os.path.realpath(os.path.abspath(strip_long_path(proj_dir))))
    m_norm = os.path.normcase(os.path.realpath(os.path.abspath(strip_long_path(memorial_path))))
    try:
        if os.path.commonpath([p_norm, m_norm]) != p_norm:
            return None
        return os.path.relpath(
            strip_long_path(os.path.abspath(memorial_path)),
            strip_long_path(os.path.abspath(proj_dir)),
        ).replace("\\", "/")
    except ValueError:
        return None


def _strip_abs_paths_for_portable_html(obj: Any, proj_dir: str = "") -> None:
    """Recursively strip machine-specific absolute paths when relative paths exist."""
    if isinstance(obj, list):
        for item in obj:
            _strip_abs_paths_for_portable_html(item, proj_dir)
        return
    if not isinstance(obj, dict):
        return
    if obj.get("rel_path"):
        obj.pop("absPath", None)
        obj.pop("fileUri", None)
    for k in ("projectDir", "memorialPath", "memorialUri"):
        obj.pop(k, None)
    mem_obj = obj.get("memorial")
    if isinstance(mem_obj, dict) and isinstance(mem_obj.get("path"), str):
        rel_m = _compute_memorial_rel_path(proj_dir, mem_obj["path"])
        mem_obj["path"] = rel_m if rel_m else os.path.basename(mem_obj["path"])
    for v in obj.values():
        if isinstance(v, (dict, list)):
            _strip_abs_paths_for_portable_html(v, proj_dir)


def _match_code_strict(code: str, text_upper: str) -> Optional[int]:
    """Return 0 for exact text match, 1 for strict token-boundary match, or None."""
    c = (code or "").strip().upper()
    if len(c) < 2:
        return None
    t = (text_upper or "").strip().upper()
    if not t:
        return None
    if t == c:
        return 0
    if re.search(r"(?<![A-Z0-9\-/])" + re.escape(c) + r"(?![A-Z0-9\-/])", t):
        return 1
    return None


_CAD_CONTRAST_LUT = bytes(
    255 if v >= 252 else int(round(((v / 251.0) ** 3.2) * 180)) for v in range(256)
)


def _enhance_cad_crop(
    pix: pymupdf.Pixmap,
    clip: pymupdf.Rect,
    target_rect: pymupdf.Rect,
) -> pymupdf.Pixmap:
    """Boost ultra-light CAD XREF gray lines and draw a crisp red highlight box around target_rect."""
    w, h = pix.width, pix.height
    if w <= 0 or h <= 0 or pix.n != 3:
        return pix

    buf = bytearray(pix.samples.translate(_CAD_CONTRAST_LUT))

    if clip.width > 0 and clip.height > 0:
        sx = w / clip.width
        sy = h / clip.height
        pad_px = 5
        x0 = max(0, min(w - 1, int(round((target_rect.x0 - clip.x0) * sx)) - pad_px))
        y0 = max(0, min(h - 1, int(round((target_rect.y0 - clip.y0) * sy)) - pad_px))
        x1 = max(0, min(w - 1, int(round((target_rect.x1 - clip.x0) * sx)) + pad_px))
        y1 = max(0, min(h - 1, int(round((target_rect.y1 - clip.y0) * sy)) + pad_px))

        if x1 >= x0 and y1 >= y0:
            thickness = 3
            red = b"\xdc\x26\x26"  # RGB(220, 38, 38)
            row_red = red * (x1 - x0 + 1)
            for y in range(y0, min(h, y0 + thickness)):
                off = (y * w + x0) * 3
                buf[off : off + len(row_red)] = row_red
            for y in range(max(0, y1 - thickness + 1), y1 + 1):
                off = (y * w + x0) * 3
                buf[off : off + len(row_red)] = row_red
            lx1 = min(w, x0 + thickness)
            left_red = red * (lx1 - x0)
            rx0 = max(0, x1 - thickness + 1)
            right_red = red * (x1 + 1 - rx0)
            for y in range(y0, y1 + 1):
                loff = (y * w + x0) * 3
                buf[loff : loff + len(left_red)] = left_red
                roff = (y * w + rx0) * 3
                buf[roff : roff + len(right_red)] = right_red

    return pymupdf.Pixmap(pymupdf.csRGB, w, h, bytes(buf), False)


def _render_evidence_crops(
    model: Dict[str, Any],
    out_dir: str,
    *,
    conn: Optional[sqlite3.Connection] = None,
    max_crops: int = 120,
    pad: float = 110.0,
    dpi: int = 200,
) -> List[str]:
    """Render unique PDF bbox crops once per PDF and attach cropRelPath to quantifiedBom + traceMatrix."""
    proj_dir = model["meta"]["projectDir"]
    scope = model["meta"].get("scope")
    latest_only = bool(model["meta"].get("latestOnly", True))

    # Clean stale PNGs in crops/ and crops/pages/ so old runs never leave mismatched thumbnails behind
    crops_dir = os.path.join(out_dir, "crops")
    pages_dir = os.path.join(crops_dir, "pages")
    for clean_d in (crops_dir, pages_dir):
        if os.path.isdir(long_path(clean_d)):
            for fn in os.listdir(long_path(clean_d)):
                if fn.lower().endswith(".png"):
                    try:
                        os.remove(long_path(os.path.join(clean_d, fn)))
                    except OSError:
                        pass

    unique_jobs: Dict[Tuple[str, int, str], Tuple[int, str]] = {}
    jobs_by_pdf: Dict[str, List[List[Any]]] = {}
    queued_by_item_page: Dict[Tuple[str, str, int], List[Tuple[pymupdf.Rect, Tuple[int, str], List[Any]]]] = {}
    unique_crop_count = 0

    def _parse_bbox_rect(bbox_str: str) -> Optional[pymupdf.Rect]:
        try:
            coords = [float(x) for x in bbox_str.split(",")]
            if len(coords) == 4:
                return pymupdf.Rect(*coords)
        except ValueError:
            pass
        return None

    def _queue_job(tag_or_code: str, abs_pdf: str, page: int, bbox: str) -> Optional[str]:
        nonlocal unique_crop_count
        key = (abs_pdf, page, bbox)
        if key in unique_jobs:
            return unique_jobs[key][1]

        new_rect = _parse_bbox_rect(bbox)
        item_page_key = (tag_or_code.upper(), abs_pdf, page)
        if new_rect is not None:
            margin = 6.0
            for entry in queued_by_item_page.get(item_page_key, []):
                ex_rect, ex_job_meta, ex_job_rec = entry
                if (
                    ex_rect.x0 - margin <= new_rect.x1
                    and ex_rect.x1 + margin >= new_rect.x0
                    and ex_rect.y0 - margin <= new_rect.y1
                    and ex_rect.y1 + margin >= new_rect.y0
                ):
                    ex_rect |= new_rect
                    ex_job_rec[1] = f"{ex_rect.x0:.1f},{ex_rect.y0:.1f},{ex_rect.x1:.1f},{ex_rect.y1:.1f}"
                    unique_jobs[key] = ex_job_meta
                    return ex_job_meta[1]

        if unique_crop_count >= max_crops:
            return None
        unique_crop_count += 1
        idx = unique_crop_count
        safe_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", tag_or_code)[:32]
        rel_crop = f"crops/{idx}_{safe_tag}_p{page}.png"
        job_meta = (idx, rel_crop)
        job_rec: List[Any] = [page, bbox, rel_crop, tag_or_code]
        unique_jobs[key] = job_meta
        jobs_by_pdf.setdefault(abs_pdf, []).append(job_rec)
        if new_rect is not None:
            queued_by_item_page.setdefault(item_page_key, []).append((new_rect, job_meta, job_rec))
        return rel_crop

    # 1. Allocate up to min(80, max_crops // 2) crops for quantifiedBom items
    bom_budget = min(80, max(1, max_crops // 2)) if max_crops > 1 else max_crops
    bom_items = model.get("quantifiedBom") or []

    # Build strict fallback pdf_annot index from scoped PDFs in SQLite
    annot_by_token: Dict[str, List[Tuple[int, str, str, Optional[str], int, str, str]]] = {}
    if conn is not None and bom_items:
        where = ["ext = '.pdf'"]
        params: List[Any] = []
        if latest_only:
            where.append("is_latest = 1")
        if scope and scope != "ALL":
            where.append("LOWER(rel_path) LIKE ?")
            params.append(f"%{scope.lower()}%")
        pdf_rows = conn.execute(
            f"SELECT rel_path, sha256, doc_code FROM files WHERE {' AND '.join(where)}",
            params,
        ).fetchall()
        sha_map: Dict[str, List[Tuple[str, Optional[str]]]] = {}
        for pr in pdf_rows:
            sha_map.setdefault(pr["sha256"], []).append((pr["rel_path"], pr["doc_code"]))
        strict_tok_re = re.compile(r"(?<![A-Z0-9\-/])([A-Z0-9][A-Z0-9\-\./]{1,24})(?![A-Z0-9\-/])")
        for sha_batch in _chunked(sorted(sha_map.keys())):
            ph = ",".join("?" for _ in sha_batch)
            crows = conn.execute(
                f"SELECT sha256, page, location, bbox, text FROM chunks "
                f"WHERE sha256 IN ({ph}) AND kind = 'pdf_annot' AND bbox IS NOT NULL",
                sha_batch,
            ).fetchall()
            for cr in crows:
                txt = (cr["text"] or "").strip().upper()
                if not txt or not cr["page"]:
                    continue
                tokens = set(strict_tok_re.findall(txt))
                if len(txt) >= 2:
                    tokens.add(txt)
                for rp, dc in sha_map.get(cr["sha256"], []):
                    abs_pdf = strip_long_path(os.path.abspath(os.path.join(proj_dir, rp)))
                    for tok in tokens:
                        if len(tok) < 2:
                            continue
                        rank = 0 if txt == tok else 1
                        bucket = annot_by_token.setdefault(tok, [])
                        if len(bucket) < 12:
                            bucket.append((rank, abs_pdf, rp, dc, int(cr["page"]), cr["location"], cr["bbox"]))

    bom_pending_links: List[Tuple[Dict[str, Any], Tuple[str, int, str], Dict[str, Any]]] = []
    bom_prio = {"QUANTIFICADO": 0, "QUANTIFICADO_SEM_MEMORIAL": 0, "USO_SEM_QTD": 1, "SEM_OCORRENCIA": 9}
    ordered_bom = sorted(bom_items, key=lambda r: (bom_prio.get(r.get("status", ""), 9), -float(r.get("totalQty", 0.0))))

    for row in ordered_bom:
        if unique_crop_count >= bom_budget:
            break
        if row.get("status") == "SEM_OCORRENCIA":
            continue
        code = row["codigo"].upper()
        if len(code) < 2:
            continue
        cands: List[Tuple[int, str, str, Optional[str], int, str, str, str]] = []
        # Priority 0: exact bbox from quantified sources (e.g. ZH typical material table)
        for s in row.get("sources", []):
            rp = s.get("rel_path", "")
            page = s.get("page")
            bbox = s.get("bbox")
            if rp.lower().endswith(".pdf") and page and bbox:
                abs_pdf = strip_long_path(os.path.abspath(os.path.join(proj_dir, rp)))
                cands.append((0, abs_pdf, rp, s.get("doc_code"), int(page), s.get("location", f"p.{page}"), bbox, s.get("fileUri") or _to_file_uri(abs_pdf, page=int(page))))
        # Priority 1/2: strict token-boundary pdf_annot fallback (exact text first, then strict boundary)
        for rank, abs_pdf, rp, dc, pg, loc, bbox in sorted(annot_by_token.get(code, []), key=lambda x: (x[0], x[4])):
            cands.append((rank + 1, abs_pdf, rp, dc, pg, loc, bbox, _to_file_uri(abs_pdf, page=pg)))

        cands.sort(key=lambda x: (x[0], x[4]))
        seen_for_item: Set[str] = set()
        for _prio, abs_pdf, rp, dc, pg, loc, bbox, furi in cands:
            k = (abs_pdf, pg, bbox)
            if len(seen_for_item) >= 3:
                break
            if k not in unique_jobs and unique_crop_count >= bom_budget:
                break
            rel_crop = _queue_job(code, abs_pdf, pg, bbox)
            if rel_crop and rel_crop not in seen_for_item:
                seen_for_item.add(rel_crop)
                bom_pending_links.append((row, k, {
                    "cropRelPath": rel_crop,
                    "rel_path": rp,
                    "doc_code": dc or os.path.basename(rp),
                    "page": pg,
                    "location": loc,
                    "absPath": abs_pdf,
                    "fileUri": furi,
                }))

    # 2. Allocate remaining budget for traceMatrix TAG crops
    status_prio = {"LAYOUT_ONLY": 0, "OK": 1, "LIST_ONLY": 2, "SINGLE_DOC": 3}
    candidates: List[Tuple[int, str, int, str, Dict[str, Any]]] = []
    for row in model.get("traceMatrix", []):
        prio = status_prio.get(row.get("status", ""), 9)
        for ev in row.get("evidences", []):
            rp = ev.get("rel_path", "")
            page = ev.get("page")
            bbox = ev.get("bbox")
            if not rp.lower().endswith(".pdf") or not page or not bbox:
                continue
            abs_pdf = os.path.abspath(os.path.join(proj_dir, rp))
            candidates.append((prio, row["tag"], int(page), bbox, ev | {"_abs": abs_pdf}))

    candidates.sort(key=lambda c: (c[0], c[1], c[2]))
    for _, tag, page, bbox, ev_copy in candidates:
        _queue_job(tag, ev_copy["_abs"], page, bbox)

    crops_dir = os.path.join(out_dir, "crops")
    pages_dir = os.path.join(crops_dir, "pages")
    os.makedirs(long_path(crops_dir), exist_ok=True)
    rendered_rel_paths: Set[str] = set()
    rendered_pages: Dict[Tuple[str, int], str] = {}
    crop_extra: Dict[str, Dict[str, Any]] = {}
    page_counter = 0
    written_files: List[str] = []

    area_pdf_set: Set[str] = set()
    for a in model.get("areasSummary", []):
        arp = a.get("rel_path", "")
        if arp.lower().endswith(".pdf"):
            area_pdf_set.add(strip_long_path(os.path.abspath(os.path.join(proj_dir, arp))))

    def _ensure_page_png(doc_obj: Any, abs_pdf_path: str, page_num_1: int, target_max_dim: float) -> Optional[str]:
        nonlocal page_counter
        pk = (abs_pdf_path, page_num_1)
        if pk in rendered_pages:
            return rendered_pages[pk]
        p_idx = page_num_1 - 1
        if p_idx < 0 or p_idx >= len(doc_obj):
            return None
        pg = doc_obj[p_idx]
        page_counter += 1
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(abs_pdf_path).stem)[:28]
        rel_pg = f"crops/pages/{page_counter}_{stem}_p{page_num_1}.png"
        os.makedirs(long_path(pages_dir), exist_ok=True)
        max_dim = max(pg.rect.width, pg.rect.height)
        scale = min(3.2, max(0.5, target_max_dim / max_dim)) if max_dim > 0 else 1.0
        p_pix = pg.get_pixmap(matrix=pymupdf.Matrix(scale, scale), annots=True, alpha=False)
        if p_pix.n == 3 and p_pix.width > 0 and p_pix.height > 0:
            p_pix = pymupdf.Pixmap(
                pymupdf.csRGB,
                p_pix.width,
                p_pix.height,
                p_pix.samples.translate(_CAD_CONTRAST_LUT),
                False,
            )
        out_pg_png = os.path.join(out_dir, rel_pg)
        p_pix.save(long_path(out_pg_png))
        rendered_pages[pk] = rel_pg
        written_files.append(strip_long_path(os.path.abspath(out_pg_png)))
        return rel_pg

    for abs_pdf, pdf_jobs in jobs_by_pdf.items():
        if not os.path.exists(long_path(abs_pdf)):
            continue
        doc = pymupdf.open(long_path(abs_pdf))
        try:
            for page_num, bbox_str, rel_crop, _ in pdf_jobs:
                pidx = page_num - 1
                if pidx < 0 or pidx >= len(doc):
                    continue
                try:
                    coords = [float(x) for x in bbox_str.split(",")]
                    if len(coords) != 4:
                        continue
                except ValueError:
                    continue
                page = doc[pidx]
                rect = pymupdf.Rect(*coords)
                if page.rotation != 0:
                    rect = rect * page.rotation_matrix
                eff_pad = max(pad, min(180.0, min(page.rect.width, page.rect.height) * 0.085))
                clip = pymupdf.Rect(
                    max(page.rect.x0, rect.x0 - eff_pad),
                    max(page.rect.y0, rect.y0 - eff_pad),
                    min(page.rect.x1, rect.x1 + eff_pad),
                    min(page.rect.y1, rect.y1 + eff_pad),
                )
                if clip.is_empty or clip.width <= 0 or clip.height <= 0:
                    continue
                out_png = os.path.join(out_dir, rel_crop)
                pix = page.get_pixmap(clip=clip, dpi=dpi, annots=True, alpha=False)
                pix = _enhance_cad_crop(pix, clip, rect)
                pix.save(long_path(out_png))
                rendered_rel_paths.add(rel_crop)
                written_files.append(strip_long_path(os.path.abspath(out_png)))

                clean_abs = strip_long_path(os.path.abspath(abs_pdf))
                rel_page = _ensure_page_png(doc, clean_abs, page_num, 6400.0 if clean_abs in area_pdf_set else 1800.0)
                if rel_page:
                    pw = page.rect.width or 1.0
                    ph = page.rect.height or 1.0
                    nx0 = max(0.0, min(1.0, (rect.x0 - page.rect.x0) / pw))
                    ny0 = max(0.0, min(1.0, (rect.y0 - page.rect.y0) / ph))
                    nx1 = max(0.0, min(1.0, (rect.x1 - page.rect.x0) / pw))
                    ny1 = max(0.0, min(1.0, (rect.y1 - page.rect.y0) / ph))
                    crop_extra[rel_crop] = {
                        "pageRelPath": rel_page,
                        "normBbox": [round(nx0, 5), round(ny0, 5), round(nx1, 5), round(ny1, 5)],
                        "bbox": bbox_str,
                    }
        finally:
            doc.close()

    # Build interactivePages + ALL clickable TAG, Cable, Section & Orphan-Cable hotspots for every PDF in areasSummary (Planta 2D)
    trace_rows = model.get("traceMatrix", [])
    cable_rows = model.get("cableTraces", [])
    sec_target_re = re.compile(r"^(CORTE|VISTA|SE[ÇC][ÃA]O)\s+([A-Z]{1,2})(?:\s*[-–]\s*\2)?$")
    orphan_cable_re = re.compile(
        r"^(?:CCP\d+(?:-[A-Z0-9]{1,3})?-(?:PE|IE)|PETGEN\d+-\d+|DS-RM\d{3,4}[A-Z]?|C\d{2}-\d{1,2}|(?:UP|LP|CCP|QDSA|DJC|A\dFV)\d{1,2}-\d{1,2}[A-Z]?|(?:CFO|CTT|CBP|CS|CE|CP|CR|MC[A-Z]{0,2}\([^)]+\))-[A-Z0-9\-]{2,28})$"
    )
    strict_tok_p2d_re = re.compile(r"(?<![A-Z0-9\-/])([A-Z0-9][A-Z0-9\-\./\(\)]{2,28})(?![A-Z0-9\-/])")
    prose_word_re = re.compile(r"^[A-ZÀ-ÿ]{2,}\.?$")

    def _is_prose_annot(txt: str) -> bool:
        """True for multi-word description/note sentences (e.g. 'PAINEL DE SELAGEM DA BOMBA RM-1601A')."""
        s = (txt or "").strip()
        if len(s) < 20:
            return False
        toks = s.split()
        if len(toks) < 3:
            return False
        alpha_words = sum(1 for w in toks if prose_word_re.match(w))
        return alpha_words >= 2
    known_tags_upper: Set[str] = set()
    for tr in trace_rows:
        tu = tr["tag"].upper()
        known_tags_upper.add(tu)
        known_tags_upper.add(tu.replace("-", ""))
        for al in tr.get("aliases") or []:
            au = al.upper()
            known_tags_upper.add(au)
            known_tags_upper.add(au.replace("-", ""))
    for cr in cable_rows:
        cu = cr["tag"].upper()
        known_tags_upper.add(cu)
        known_tags_upper.add(cu.replace("-", ""))

    def _bbox_to_norm(doc_obj: Any, pno_1: int, bbox_s: str) -> Optional[List[float]]:
        if pno_1 < 1 or pno_1 > len(doc_obj):
            return None
        try:
            coords = [float(x) for x in str(bbox_s).split(",")]
            if len(coords) != 4:
                return None
        except ValueError:
            return None
        pg_obj = doc_obj[pno_1 - 1]
        r_obj = pymupdf.Rect(*coords)
        if pg_obj.rotation != 0:
            r_obj = r_obj * pg_obj.rotation_matrix
        pw_v = pg_obj.rect.width or 1.0
        ph_v = pg_obj.rect.height or 1.0
        nx0_v = max(0.0, min(1.0, (r_obj.x0 - pg_obj.rect.x0) / pw_v))
        ny0_v = max(0.0, min(1.0, (r_obj.y0 - pg_obj.rect.y0) / ph_v))
        nx1_v = max(0.0, min(1.0, (r_obj.x1 - pg_obj.rect.x0) / pw_v))
        ny1_v = max(0.0, min(1.0, (r_obj.y1 - pg_obj.rect.y0) / ph_v))
        if nx1_v <= nx0_v or ny1_v <= ny0_v:
            return None
        return [round(nx0_v, 5), round(ny0_v, 5), round(nx1_v, 5), round(ny1_v, 5)]

    trace_by_norm: Dict[str, Dict[str, Any]] = {}
    for tr in trace_rows:
        trace_by_norm[normalize_tag_key(tr["tag"])] = tr
        for al in tr.get("aliases") or []:
            trace_by_norm[normalize_tag_key(al)] = tr

    for area in model.get("areasSummary", []):
        arp = area.get("rel_path", "")
        if not arp.lower().endswith(".pdf"):
            continue
        abs_pdf = strip_long_path(os.path.abspath(os.path.join(proj_dir, arp)))
        if not os.path.exists(long_path(abs_pdf)):
            continue
        adc = area.get("doc_code") or ""
        ev_by_page: Dict[int, List[Tuple[str, Dict[str, Any], Dict[str, Any], bool]]] = {}
        for row in trace_rows:
            for ev in row.get("evidences", []):
                ev_rp = ev.get("rel_path", "")
                ev_dc = ev.get("doc_code") or ""
                if ev_rp == arp or (adc and ev_dc == adc):
                    pg = ev.get("page")
                    bb = ev.get("bbox")
                    if pg and bb:
                        ev_by_page.setdefault(int(pg), []).append(("inst", row, ev, False))
        for crow in cable_rows:
            for ev in crow.get("evidences", []):
                ev_rp = ev.get("rel_path", "")
                ev_dc = ev.get("doc_code") or ""
                if ev_rp == arp or (adc and ev_dc == adc):
                    pg = ev.get("page")
                    bb = ev.get("bbox")
                    if pg and bb:
                        ev_by_page.setdefault(int(pg), []).append(("cable", crow, ev, True))

        # Query all pdf_annot chunks (with prior-rev fallback for 0-annot PDFs) for Section/View, Orphan & Fallback TAGs
        extra_spots_by_page: Dict[int, List[Dict[str, Any]]] = {}
        pages_needed_set: Set[int] = set(ev_by_page.keys())
        interactive_pages: List[Dict[str, Any]] = []
        doc = pymupdf.open(long_path(abs_pdf))
        bbox_doc = doc
        try:
            annot_sha: Optional[str] = None
            fb_rel: Optional[str] = None
            fb_rev: Optional[str] = None
            if conn is not None:
                frow = conn.execute("SELECT sha256, pages FROM files WHERE rel_path = ? LIMIT 1", (arp,)).fetchone()
                if frow:
                    annot_sha, fb_rel, fb_rev = _resolve_layout_annot_sha(conn, frow["sha256"], adc, frow["pages"])
                    if fb_rel:
                        fb_abs = strip_long_path(os.path.abspath(os.path.join(proj_dir, fb_rel)))
                        if os.path.exists(long_path(fb_abs)):
                            bbox_doc = pymupdf.open(long_path(fb_abs))
                            area["annotFallbackRev"] = fb_rev

                    annot_text_by_key: Dict[Tuple[int, str], str] = {}
                    if annot_sha:
                        arows = conn.execute(
                            "SELECT page, bbox, text FROM chunks WHERE sha256 = ? AND kind = 'pdf_annot' AND bbox IS NOT NULL",
                            (annot_sha,),
                        ).fetchall()
                        for ar in arows:
                            annot_text_by_key[(int(ar["page"] or 0), str(ar["bbox"]))] = (ar["text"] or "").strip()

                        # Include all inst_tag entities on this sheet (covers both prior-rev fallback and tags beyond traceMatrix cap)
                        erows = conn.execute(
                            "SELECT page, bbox, value FROM entities WHERE sha256 = ? AND kind = 'inst_tag' AND bbox IS NOT NULL",
                            (annot_sha,),
                        ).fetchall()
                        for er in erows:
                            pno_e = int(er["page"] or 0)
                            val_e = (er["value"] or "").strip().upper()
                            if not val_e or pno_e < 1 or pno_e > len(doc):
                                continue
                            raw_annot_e = annot_text_by_key.get((pno_e, str(er["bbox"])), "")
                            if raw_annot_e and _is_prose_annot(raw_annot_e):
                                continue
                            tr_match = trace_by_norm.get(normalize_tag_key(val_e))
                            # If the full annotation is a cable tag (e.g. CTT-TE3616-1) and the embedded inst_tag is not OK,
                            # let Step C emit the exact full cable tag instead of a truncated LAYOUT_ONLY substring.
                            if raw_annot_e and orphan_cable_re.match(raw_annot_e.upper()) and (not tr_match or tr_match.get("status") != "OK"):
                                continue
                            nb = _bbox_to_norm(bbox_doc, pno_e, er["bbox"])
                            if not nb:
                                continue
                            extra_spots_by_page.setdefault(pno_e, []).append({
                                "tag": tr_match["tag"] if tr_match else val_e,
                                "kind": "inst",
                                "status": tr_match.get("status", "OK") if tr_match else "LAYOUT_ONLY",
                                "meaning": tr_match.get("meaning", "") if tr_match else decode_tag_meaning(val_e),
                                "normBbox": nb,
                                "bbox": er["bbox"],
                            })
                            pages_needed_set.add(pno_e)
                        # Step A: Section/View targets (strip AutoCAD %%U underline prefix)
                        sec_targets: Dict[str, Dict[str, Any]] = {}
                        for ar in arows:
                            pno_a = int(ar["page"] or 0)
                            raw_t = (ar["text"] or "").strip()
                            if not raw_t or pno_a < 1 or pno_a > len(doc):
                                continue
                            norm_t = re.sub(r"^(?:%%[Uu])+", "", raw_t).strip().upper()
                            sm = sec_target_re.match(norm_t)
                            if sm:
                                kw, ltr = sm.group(1), sm.group(2)
                                if ltr not in sec_targets:
                                    nb = _bbox_to_norm(bbox_doc, pno_a, ar["bbox"])
                                    if nb:
                                        lbl = f"{kw} {ltr}" if kw == "VISTA" else f"{kw} {ltr}-{ltr}"
                                        sec_targets[ltr] = {
                                            "label": lbl,
                                            "page": pno_a,
                                            "normBbox": nb,
                                            "bbox": ar["bbox"],
                                        }
                                        pages_needed_set.add(pno_a)
                        # Step B: Link callout bubbles to targets (cross-page OR same-page with dist >= 0.08) + back-links
                        first_callout: Dict[str, Tuple[int, List[float]]] = {}
                        for ar in arows:
                            pno_a = int(ar["page"] or 0)
                            raw_t = (ar["text"] or "").strip()
                            if not raw_t or pno_a < 1 or pno_a > len(doc):
                                continue
                            norm_t = re.sub(r"^(?:%%[Uu])+", "", raw_t).strip().upper()
                            if norm_t in sec_targets:
                                tgt = sec_targets[norm_t]
                                nb = _bbox_to_norm(bbox_doc, pno_a, ar["bbox"])
                                if not nb:
                                    continue
                                if pno_a == tgt["page"]:
                                    cx1 = (nb[0] + nb[2]) / 2.0
                                    cy1 = (nb[1] + nb[3]) / 2.0
                                    cx2 = (tgt["normBbox"][0] + tgt["normBbox"][2]) / 2.0
                                    cy2 = (tgt["normBbox"][1] + tgt["normBbox"][3]) / 2.0
                                    if math.hypot(cx1 - cx2, cy1 - cy2) < 0.08:
                                        continue
                                extra_spots_by_page.setdefault(pno_a, []).append({
                                    "tag": tgt["label"],
                                    "kind": "section",
                                    "status": "SECTION",
                                    "meaning": f"Ir para {tgt['label']} (p.{tgt['page']})",
                                    "normBbox": nb,
                                    "bbox": ar["bbox"],
                                    "targetPage": tgt["page"],
                                    "targetNormBbox": tgt["normBbox"],
                                })
                                pages_needed_set.add(pno_a)
                                first_callout.setdefault(norm_t, (pno_a, nb))
                        for ltr, (c_pg, c_nb) in first_callout.items():
                            tgt = sec_targets[ltr]
                            extra_spots_by_page.setdefault(tgt["page"], []).append({
                                "tag": tgt["label"],
                                "kind": "section",
                                "status": "SECTION",
                                "meaning": f"Voltar para planta (p.{c_pg})",
                                "normBbox": tgt["normBbox"],
                                "bbox": tgt["bbox"],
                                "targetPage": c_pg,
                                "targetNormBbox": c_nb,
                            })
                        # Step C: Orphan electrical/instrumentation circuits (on 2D plan, missing from all LCs)
                        for ar in arows:
                            pno_a = int(ar["page"] or 0)
                            raw_t = (ar["text"] or "").strip().upper()
                            if not raw_t or pno_a < 1 or pno_a > len(doc):
                                continue
                            if _is_prose_annot(raw_t):
                                continue
                            toks = set(strict_tok_p2d_re.findall(raw_t))
                            if len(raw_t) >= 3:
                                toks.add(raw_t)
                            for tok in sorted(toks):
                                if not orphan_cable_re.match(tok):
                                    continue
                                if tok in known_tags_upper or tok.replace("-", "") in known_tags_upper:
                                    continue
                                nb = _bbox_to_norm(bbox_doc, pno_a, ar["bbox"])
                                if nb:
                                    extra_spots_by_page.setdefault(pno_a, []).append({
                                        "tag": tok,
                                        "kind": "orphan_cable",
                                        "status": "ORPHAN_CABLE",
                                        "meaning": "Circuito na planta (ausente nas LCs .xlsx)",
                                        "normBbox": nb,
                                        "bbox": ar["bbox"],
                                    })
                                    pages_needed_set.add(pno_a)

            pages_needed = sorted(p for p in pages_needed_set if 1 <= p <= len(doc)) or [1]
            for pno in pages_needed:
                if pno < 1 or pno > len(doc):
                    continue
                rel_pg = _ensure_page_png(doc, abs_pdf, pno, 6400.0)
                if not rel_pg:
                    continue
                hotspots: List[Dict[str, Any]] = []
                seen_spots: Set[Tuple[str, float, float]] = set()
                seen_centers: Set[Tuple[float, float]] = set()
                for hkind, row, ev, use_fb in ev_by_page.get(pno, []):
                    if hkind == "inst":
                        raw_ev_txt = annot_text_by_key.get((pno, str(ev["bbox"])), "")
                        if raw_ev_txt and _is_prose_annot(raw_ev_txt):
                            continue
                        if raw_ev_txt and orphan_cable_re.match(raw_ev_txt.upper()) and row.get("status") != "OK":
                            continue
                    src_doc = bbox_doc if use_fb else doc
                    nb = _bbox_to_norm(src_doc, pno, str(ev["bbox"]))
                    if not nb:
                        continue
                    ctr = (round((nb[0] + nb[2]) / 2.0, 3), round((nb[1] + nb[3]) / 2.0, 3))
                    dedup_k = (row["tag"], ctr[0], ctr[1])
                    if dedup_k in seen_spots:
                        continue
                    seen_spots.add(dedup_k)
                    seen_centers.add(ctr)
                    if hkind == "cable":
                        hotspots.append({
                            "tag": row["tag"],
                            "kind": "cable",
                            "status": "CABLE",
                            "meaning": "Cabo / Circuito (LC)",
                            "normBbox": nb,
                            "bbox": ev["bbox"],
                        })
                    else:
                        hotspots.append({
                            "tag": row["tag"],
                            "kind": "inst",
                            "status": row.get("status", "OK"),
                            "meaning": row.get("meaning", ""),
                            "normBbox": nb,
                            "bbox": ev["bbox"],
                        })
                for ex_spot in extra_spots_by_page.get(pno, []):
                    nb = ex_spot["normBbox"]
                    ctr = (round((nb[0] + nb[2]) / 2.0, 3), round((nb[1] + nb[3]) / 2.0, 3))
                    dedup_k = (ex_spot["tag"], ctr[0], ctr[1])
                    if dedup_k in seen_spots:
                        continue
                    # Avoid stacking an orphan_cable directly on top of an already-placed cable/inst hotspot at same bbox
                    if ex_spot.get("kind") == "orphan_cable" and ctr in seen_centers:
                        continue
                    seen_spots.add(dedup_k)
                    seen_centers.add(ctr)
                    hotspots.append(ex_spot)

                # Detect PLANTA CHAVE area numbers (510, 511, 600, 610..614) in right-hand title block and link them
                if "_keyplan_map" not in locals():
                    _kp_suffix_to_num = {
                        "1": "510", "2": "511", "3": "600", "4": "610",
                        "5": "611", "6": "612", "7": "613", "8": "614",
                    }
                    _keyplan_map: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
                    for _ar in model.get("areasSummary", []):
                        _dc = (_ar.get("doc_code") or "").upper()
                        _m_kp = re.search(r"&CR-([EJ])-ZC\s*[78]00([1-8])\b", _dc)
                        if _m_kp:
                            _disc, _dig = _m_kp.group(1), _m_kp.group(2)
                            _anum = _kp_suffix_to_num.get(_dig, "")
                            if _anum:
                                _keyplan_map[(_disc, _anum)] = (
                                    _ar.get("rel_path", ""),
                                    _ar.get("doc_code", ""),
                                    _ar.get("doc_title", ""),
                                )
                _cur_dc = (area.get("doc_code") or "").upper()
                _m_cur_d = re.search(r"&CR-([EJ])-", _cur_dc)
                _cur_disc = _m_cur_d.group(1) if _m_cur_d else "J"
                _pg_kp = doc[pno - 1]
                _kp_pw, _kp_ph = (_pg_kp.rect.width or 1.0), (_pg_kp.rect.height or 1.0)
                _kp_rm = _pg_kp.rotation_matrix if _pg_kp.rotation else pymupdf.Matrix(1, 0, 0, 1, 0, 0)
                _kp_seen: Set[str] = set()
                _kp_cands: List[Tuple[str, pymupdf.Rect]] = []
                for _w in _pg_kp.get_text("words"):
                    if _w[4] in ("510", "511", "600", "610", "611", "612", "613", "614"):
                        _wr = pymupdf.Rect(_w[0], _w[1], _w[2], _w[3])
                        if _pg_kp.rotation:
                            _wr = _wr * _kp_rm
                        _kp_cands.append((_w[4], _wr))
                if not _kp_cands:
                    for _a in (_pg_kp.annots() or []):
                        _ac = ((_a.info or {}).get("content") or "").strip()
                        if _ac in ("510", "511", "600", "610", "611", "612", "613", "614"):
                            _ar_rc = (_a.rect * _kp_rm) if _pg_kp.rotation else pymupdf.Rect(_a.rect)
                            _kp_cands.append((_ac, _ar_rc))
                for _anum, _krc in _kp_cands:
                    if _anum in _kp_seen:
                        continue
                    _nx0 = (_krc.x0 - _pg_kp.rect.x0) / _kp_pw
                    _ny0 = (_krc.y0 - _pg_kp.rect.y0) / _kp_ph
                    _nx1 = (_krc.x1 - _pg_kp.rect.x0) / _kp_pw
                    _ny1 = (_krc.y1 - _pg_kp.rect.y0) / _kp_ph
                    # Planta Chave sits in the right-hand title block (x >= 0.78, y in 0.54..0.88)
                    if not (0.78 <= _nx0 <= 0.99 and 0.54 <= _ny0 <= 0.88):
                        continue
                    _tgt = _keyplan_map.get((_cur_disc, _anum)) or _keyplan_map.get(("J", _anum))
                    if not _tgt or not _tgt[0]:
                        continue
                    _kp_seen.add(_anum)
                    _pad_x, _pad_y = 0.008, 0.006
                    _kp_nb = [
                        round(max(0.0, _nx0 - _pad_x), 5),
                        round(max(0.0, _ny0 - _pad_y), 5),
                        round(min(1.0, _nx1 + _pad_x), 5),
                        round(min(1.0, _ny1 + _pad_y), 5),
                    ]
                    hotspots.append({
                        "tag": f"ÁREA {_anum}",
                        "kind": "keyplan",
                        "status": "SECTION",
                        "targetAreaRel": _tgt[0],
                        "targetDocCode": _tgt[1],
                        "meaning": f"Planta Chave · Abrir {_tgt[1]} ({_tgt[2]})",
                        "normBbox": _kp_nb,
                        "bbox": f"{_krc.x0:.1f},{_krc.y0:.1f},{_krc.x1:.1f},{_krc.y1:.1f}",
                    })

                # Resolve numbered instrument balloons (e.g. (1)..(12) in CORTE F-F) via INSTRUMENTO | No. table
                if "_balloon_map_by_area" not in locals():
                    _balloon_map_by_area: Dict[str, Tuple[Dict[int, Tuple[str, str]], Optional[str]]] = {}
                _b_key = area.get("rel_path", "")
                if _b_key not in _balloon_map_by_area:
                    _b_src_doc = bbox_doc
                    _b_extra_path: Optional[str] = None
                    _has_b_ann = any(any(bbox_doc[_i].annots() or []) for _i in range(len(bbox_doc)))
                    if not _has_b_ann and conn is not None and area.get("doc_code"):
                        _cand_rows = conn.execute(
                            """
                            SELECT rel_path FROM files
                            WHERE doc_code = ? AND lower(ext) = '.pdf' AND pages = ?
                            ORDER BY rev_num DESC, annots DESC
                            """,
                            (area.get("doc_code", ""), len(doc)),
                        ).fetchall()
                        for _cr in _cand_rows:
                            _fb_abs = strip_long_path(os.path.abspath(os.path.join(proj_dir, _cr["rel_path"])))
                            if not os.path.exists(long_path(_fb_abs)):
                                continue
                            _tmp_d = pymupdf.open(long_path(_fb_abs))
                            if any(any(_tmp_d[_i].annots() or []) for _i in range(len(_tmp_d))):
                                _b_extra_path = _fb_abs
                                _b_src_doc = _tmp_d
                                break
                            _tmp_d.close()
                    _bmap: Dict[int, Tuple[str, str]] = {}
                    try:
                        for _bp in range(len(_b_src_doc)):
                            _bpg = _b_src_doc[_bp]
                            _bann = [
                                (_ba.rect.y0, _ba.rect.x0, re.sub(r"\s+", " ", (_ba.info or {}).get("content", "")).strip())
                                for _ba in (_bpg.annots() or [])
                                if (_ba.info or {}).get("content", "").strip()
                            ]
                            _has_no = any(_x[2].upper() in ("NO.", "N°", "Nº") and _x[1] > 1800 for _x in _bann)
                            _has_in = any(_x[2].upper() == "INSTRUMENTO" and _x[1] > 1800 for _x in _bann)
                            if not (_has_no and _has_in):
                                continue
                            _yh = min(_x[0] for _x in _bann if _x[2].upper() == "INSTRUMENTO" and _x[1] > 1800)
                            _ye = min(
                                [_x[0] for _x in _bann if _x[2].upper() == "LEGENDA" and _x[1] > 1800 and _x[0] > _yh],
                                default=640.0,
                            )
                            _rann = sorted(
                                [_x for _x in _bann if (_yh + 12) <= _x[0] < (_ye - 4) and _x[1] > 1820],
                                key=lambda _t: (_t[0], _t[1]),
                            )
                            _brows: List[List[Any]] = []
                            for _x in _rann:
                                if _brows and abs(_x[0] - _brows[-1][0]) <= 10:
                                    _brows[-1][1].append(_x)
                                else:
                                    _brows.append([_x[0], [_x]])
                            for _, _grp in _brows:
                                _grp.sort(key=lambda _t: _t[1])
                                _btg = " ".join(_x[2] for _x in _grp if _x[1] < 1950).strip()
                                _bno = " ".join(_x[2] for _x in _grp if 1950 <= _x[1] < 1990).strip()
                                _bds = " ".join(_x[2] for _x in _grp if 1990 <= _x[1] < 2170).strip()
                                if _bno.isdigit() and _btg:
                                    _bmap[int(_bno)] = (_btg.upper(), _bds)
                    finally:
                        if _b_src_doc is not bbox_doc:
                            _b_src_doc.close()
                    _balloon_map_by_area[_b_key] = (_bmap, _b_extra_path)
                _cur_bmap, _b_extra_path = _balloon_map_by_area.get(_b_key, ({}, None))
                if _cur_bmap:
                    _b_doc2 = pymupdf.open(long_path(_b_extra_path)) if _b_extra_path else bbox_doc
                    try:
                        if 1 <= pno <= len(_b_doc2):
                            _bpg2 = _b_doc2[pno - 1]
                            _bpw, _bph = (_bpg2.rect.width or 1.0), (_bpg2.rect.height or 1.0)
                            _trace_status_by_tag = {
                                str(r.get("tag", "")).upper(): r.get("status", "OK")
                                for r in model.get("traceMatrix", [])
                            }
                            for _ba in (_bpg2.annots() or []):
                                _bc = ((_ba.info or {}).get("content") or "").strip()
                                if not _bc.isdigit():
                                    continue
                                _bn = int(_bc)
                                if _bn not in _cur_bmap:
                                    continue
                                _br = _ba.rect
                                # Instrument balloons are in drawing area (x < 1800) with height >= 12pt (vs 10pt conduit counts)
                                if _br.x0 >= 1800 or _br.height < 12.0 or _br.height > 30.0:
                                    continue
                                _btg, _bds = _cur_bmap[_bn]
                                _pad = 6.0
                                _bnb = [
                                    round(max(0.0, (_br.x0 - _pad - _bpg2.rect.x0) / _bpw), 5),
                                    round(max(0.0, (_br.y0 - _pad - _bpg2.rect.y0) / _bph), 5),
                                    round(min(1.0, (_br.x1 + _pad - _bpg2.rect.x0) / _bpw), 5),
                                    round(min(1.0, (_br.y1 + _pad - _bpg2.rect.y0) / _bph), 5),
                                ]
                                _bctr = (round((_bnb[0] + _bnb[2]) / 2.0, 3), round((_bnb[1] + _bnb[3]) / 2.0, 3))
                                if (_btg, _bctr[0], _bctr[1]) in seen_spots:
                                    continue
                                seen_spots.add((_btg, _bctr[0], _bctr[1]))
                                hotspots.append({
                                    "tag": _btg,
                                    "kind": "inst",
                                    "status": _trace_status_by_tag.get(_btg, "OK"),
                                    "meaning": f"Balão ({_bn}) · {_bds or _btg}",
                                    "normBbox": _bnb,
                                    "bbox": f"{_br.x0:.1f},{_br.y0:.1f},{_br.x1:.1f},{_br.y1:.1f}",
                                })
                    finally:
                        if _b_doc2 is not bbox_doc:
                            _b_doc2.close()

                interactive_pages.append({
                    "page": pno,
                    "pageRelPath": rel_pg,
                    "hotspots": hotspots,
                })
        finally:
            if bbox_doc is not doc:
                bbox_doc.close()
            doc.close()
        if interactive_pages:
            area["interactivePages"] = interactive_pages

    # Render interactive 2D pages for Hook-up Typicals (ZH 8001/8002) & Quote PDF (Solo)
    hookup_audit = model.get("hookupAudit")
    if isinstance(hookup_audit, dict) and hookup_audit.get("p2dDocs"):
        hk_p2d_areas: List[Dict[str, Any]] = []
        for hdoc in hookup_audit.get("p2dDocs", []):
            hrp = hdoc.get("rel_path", "")
            if not hrp.lower().endswith(".pdf"):
                continue
            abs_hpdf = strip_long_path(os.path.abspath(os.path.join(proj_dir, hrp)))
            if not os.path.exists(long_path(abs_hpdf)):
                continue
            target_dim = float(hdoc.get("targetMaxDim") or 2600.0)
            h_pages: List[Dict[str, Any]] = []
            doc_h = pymupdf.open(long_path(abs_hpdf))
            try:
                for pspec in hdoc.get("pagesSpec", []):
                    pno = int(pspec.get("page") or 1)
                    if pno < 1 or pno > len(doc_h):
                        continue
                    rel_pg = _ensure_page_png(doc_h, abs_hpdf, pno, target_dim)
                    if not rel_pg:
                        continue
                    h_pages.append({
                        "page": pno,
                        "pageRelPath": rel_pg,
                        "hotspots": pspec.get("hotspots") or [],
                    })
            finally:
                doc_h.close()
            if h_pages:
                hk_p2d_areas.append({
                    "rel_path": hrp,
                    "doc_code": hdoc.get("doc_code") or Path(hrp).stem,
                    "doc_title": hdoc.get("doc_title") or "",
                    "p2dGroup": hdoc.get("p2dGroup") or "03 · Típicos & Cotação (Tubing / Hook-up)",
                    "orphanCount": sum(
                        1 for p in h_pages for s in p.get("hotspots", [])
                        if s.get("status") in ("FALTANDO", "A_MAIS", "FORA_SPEC", "ERRO_ZH")
                    ),
                    "interactivePages": h_pages,
                })
        hookup_audit["p2dAreas"] = hk_p2d_areas
        hookup_audit.pop("p2dDocs", None)

    # Attach cropRelPath + pageRelPath + normBbox to all matching evidences in traceMatrix and crops on quantifiedBom
    for row in model.get("traceMatrix", []):
        for ev in row.get("evidences", []):
            rp = ev.get("rel_path", "")
            page = ev.get("page")
            bbox = ev.get("bbox")
            if not rp.lower().endswith(".pdf") or not page or not bbox:
                continue
            abs_pdf = os.path.abspath(os.path.join(proj_dir, rp))
            job = unique_jobs.get((abs_pdf, int(page), bbox))
            if job and job[1] in rendered_rel_paths:
                ev["cropRelPath"] = job[1]
                extra = crop_extra.get(job[1])
                if extra:
                    ev["pageRelPath"] = extra["pageRelPath"]
                    ev["normBbox"] = extra["normBbox"]
                    ev["bbox"] = extra["bbox"]

    for row, _k, crop_meta in bom_pending_links:
        rc = crop_meta["cropRelPath"]
        if rc in rendered_rel_paths:
            extra = crop_extra.get(rc)
            if extra:
                crop_meta["pageRelPath"] = extra["pageRelPath"]
                crop_meta["normBbox"] = extra["normBbox"]
                crop_meta["bbox"] = extra["bbox"]
            row.setdefault("crops", []).append(crop_meta)

    return written_files


def render_json(model: Dict[str, Any], out_dir: str) -> str:
    path = os.path.join(out_dir, "report_model.json")
    os.makedirs(long_path(out_dir), exist_ok=True)
    with open(long_path(path), "w", encoding="utf-8") as f:
        json.dump(model, f, ensure_ascii=False, indent=2)
    return strip_long_path(os.path.abspath(path))


def render_markdown(model: Dict[str, Any], out_dir: str) -> str:
    path = os.path.join(out_dir, "report.md")
    os.makedirs(long_path(out_dir), exist_ok=True)
    meta = model["meta"]
    m = model["metrics"]
    inv = model["inventory"]
    audit = model["catalogAudit"]

    lines: List[str] = [
        f"# Engineering Project Audit Report ({meta['profileUsed']})",
        "",
        f"- **Project:** `{meta['projectDir']}`",
        f"- **Scope:** `{meta['scope']}` (`latestOnly={meta['latestOnly']}`)",
        f"- **Generated (UTC):** `{meta['generatedAt']}`",
        f"- **Catalog / Memorial:** `{meta['memorialPath'] or 'None detected'}`",
        "",
        "## KPIs",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Scoped Files | {m['scopedFiles']} |",
        f"| Latest Files | {m['latestFiles']} |",
        f"| Missing Referenced Docs | {m['missingDocRefs']} |",
        f"| LC Codes Matched in Catalog | {m['lcCodesMatched']} |",
        f"| LC Codes Missing from Catalog | {m['lcCodesMissing']} |",
        f"| Supplier / Scope Label Cells | {m['scopeLabelOccurrences']} |",
        f"| Traced Instrument Tags (OK / Layout-Only) | {m['totalInstTags']} ({m['tagsOk']} / {m['tagsLayoutOnly']}) |",
        f"| Findings (CRITICAL / HIGH / MEDIUM / INFO) | {m['findingsCritical']} / {m['findingsHigh']} / {m['findingsMedium']} / {m['findingsInfo']} |",
        "",
        "## Findings",
        "",
    ]

    if model["findings"]:
        lines.extend(["| Severity | Category | Code | Count | Summary |", "| --- | --- | --- | ---: | --- |"])
        for fnd in model["findings"]:
            lines.append(
                f"| {fnd['severity']} | {fnd['category']} | `{fnd['code']}` | {fnd['count']} | {fnd['title']} |"
            )
    else:
        lines.append("No findings recorded.")

    lines.extend(["", "## Missing Referenced Documents", ""])
    if inv["missingDocRefs"]:
        lines.extend(["| Referenced Doc | Citations | Cited In |", "| --- | ---: | --- |"])
        for ref in inv["missingDocRefs"]:
            cited = ", ".join(f"`{p}`" for p in ref["citedIn"][:4])
            lines.append(f"| `{ref['docRef']}` | {ref['citationCount']} | {cited} |")
    else:
        lines.append("All referenced `&CR-...` documents exist in the indexed project.")

    lines.extend(["", "## BOM / Catalog Audit & Scope Breakdown", ""])
    if audit:
        lines.append(
            f"- Matched codes: **{audit['summary']['lcCodesMatchedInMemorial']}**, "
            f"Missing from catalog: **{audit['summary']['lcCodesMissingFromMemorial']}**, "
            f"Scope label occurrences: **{audit['summary']['scopeLabelOccurrences']}**"
        )
        scope_labels = audit.get("scopeLabels") or {}
        if scope_labels:
            lines.extend(["", "### Scope Labels (Excluded from Missing BOM)", "", "| Label | Occurrences |", "| --- | ---: |"])
            for lbl, cnt in scope_labels.items():
                lines.append(f"| `{lbl}` | {cnt} |")
        missing_bom = audit.get("missingFromMemorial") or []
        if missing_bom:
            lines.extend(["", "### Missing Catalog Codes", "", "| Code | Occurrences | Sample Tags | Files |", "| --- | ---: | --- | --- |"])
            for item in missing_bom[:40]:
                tags = ", ".join(item.get("sampleTags", [])[:4])
                files = ", ".join(os.path.basename(p) for p in item.get("files", [])[:3])
                lines.append(f"| `{item['codigo']}` | {item['occurrences']} | {tags} | {files} |")
    else:
        lines.append("No catalog/memorial spreadsheet or PDF was matched for BOM auditing.")

    lines.extend(["", "## Trace Matrix Summary", ""])
    if model["traceMatrix"]:
        lines.extend(
            [
                "| Tag | Meaning | Status | Docs | Areas (Layout) | Cable Lists | Typicals |",
                "| --- | --- | --- | ---: | --- | --- | --- |",
            ]
        )
        for row in model["traceMatrix"][:60]:
            lines.append(
                f"| `{row['tag']}` | {row.get('meaning','')} | {row['status']} | {row['docCount']} | "
                f"{', '.join(row['areas'])} | {', '.join(row['cableLists'])} | {', '.join(row['typicals'])} |"
            )
    else:
        lines.append("No `inst_tag` entities found in scoped documents.")

    with open(long_path(path), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return strip_long_path(os.path.abspath(path))


def render_csv(model: Dict[str, Any], out_dir: str) -> List[str]:
    os.makedirs(long_path(out_dir), exist_ok=True)
    model["meta"]["projectRelPrefix"] = _compute_rel_prefix(model["meta"].get("projectDir", ""), out_dir)
    written: List[str] = []

    tm_path = os.path.join(out_dir, "trace_matrix.csv")
    with open(long_path(tm_path), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["tag", "status", "docCount", "areas", "cableLists", "typicals", "otherDocs", "meaning", "aliases"])
        for row in model["traceMatrix"]:
            w.writerow(
                [
                    row["tag"],
                    row["status"],
                    row["docCount"],
                    "; ".join(row["areas"]),
                    "; ".join(row["cableLists"]),
                    "; ".join(row["typicals"]),
                    "; ".join(row["otherDocs"]),
                    row.get("meaning", ""),
                    "; ".join(row.get("aliases", [])),
                ]
            )
    written.append(strip_long_path(os.path.abspath(tm_path)))

    bom_path = os.path.join(out_dir, "bom_audit.csv")
    with open(long_path(bom_path), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["status", "codigo", "occurrences", "memorialItem", "descricao", "files", "sampleTags"])
        audit = model.get("catalogAudit")
        if audit:
            for item in audit.get("missingFromMemorial", []):
                w.writerow(
                    [
                        "MISSING",
                        item["codigo"],
                        item["occurrences"],
                        "",
                        "",
                        "; ".join(item.get("files", [])),
                        "; ".join(item.get("sampleTags", [])),
                    ]
                )
            for item in audit.get("matchedInLCs", []):
                w.writerow(
                    [
                        "MATCHED",
                        item["codigo"],
                        item["occurrences"],
                        item.get("memorialItem", ""),
                        item.get("descricao", ""),
                        "; ".join(item.get("files", [])),
                        "; ".join(item.get("sampleTags", [])),
                    ]
                )
            for lbl, cnt in (audit.get("scopeLabels") or {}).items():
                w.writerow(["SCOPE_LABEL", lbl, cnt, "", "", "", ""])
    written.append(strip_long_path(os.path.abspath(bom_path)))

    fnd_path = os.path.join(out_dir, "findings.csv")
    with open(long_path(fnd_path), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["severity", "category", "code", "count", "title", "detail", "samples"])
        for fnd in model["findings"]:
            w.writerow(
                [
                    fnd["severity"],
                    fnd["category"],
                    fnd["code"],
                    fnd["count"],
                    fnd["title"],
                    fnd["detail"],
                    "; ".join(fnd.get("samples", [])),
                ]
            )
    written.append(strip_long_path(os.path.abspath(fnd_path)))

    full_bom_path = os.path.join(out_dir, "bom_full_validation.csv")
    with open(long_path(full_bom_path), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "Status", "Familia", "Item", "Codigo", "Disciplina", "Descricao",
            "DuplicadoNoMemorial", "DocsNoEscopo", "DocsOutrosEscopos", "Documentos",
        ])
        audit = model.get("catalogAudit")
        if audit:
            for item in audit.get("missingFromMemorial", []):
                sample_txt = ", ".join(item.get("sampleTags", []))
                w.writerow([
                    "MISSING_FROM_MEMORIAL",
                    "Ausente no Memorial",
                    "",
                    item["codigo"],
                    "",
                    f"Ocorrencias: {item['occurrences']}. TAGs: {sample_txt}" if sample_txt else f"Ocorrencias: {item['occurrences']}",
                    0,
                    len(item.get("files", [])),
                    0,
                    "; ".join(item.get("files", [])),
                ])
            for item in audit.get("catalogItems", []):
                docs_combined = list(item.get("scopeDocs", [])) + list(item.get("otherDocs", []))
                w.writerow([
                    item["status"],
                    item["family"],
                    item["item"],
                    item["codigo"],
                    item["disciplina"],
                    item["descricao"],
                    item["duplicateCount"],
                    item["scopeDocCount"],
                    item["otherDocCount"],
                    "; ".join(docs_combined),
                ])
    written.append(strip_long_path(os.path.abspath(full_bom_path)))

    q_path = os.path.join(out_dir, "bom_quantified.csv")
    with open(long_path(q_path), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "ITEM", "AGRUPAMENTO", "COD_ENG", "DESCRICAO", "QTD_TOTAL",
            "UNIDADE", "NO_MEMORIAL", "STATUS", "FONTES_QTD", "DETALHAMENTO",
        ])
        for row in model.get("quantifiedBom", []):
            det = " | ".join(
                f"{s.get('doc_code') or os.path.basename(s.get('rel_path', ''))} {s.get('location', '')} ({s.get('scope', '')}: {s.get('qty', 0)} {s.get('unit', '')})"
                for s in row.get("sources", [])
            )
            w.writerow([
                row["item"] if row["item"] is not None else "",
                row["agrupamento"],
                row["codigo"],
                row["descricao"],
                row["totalQty"] if row["totalQty"] > 0 else "",
                row["unit"],
                "SIM" if row["inMemorial"] else "NAO",
                row["status"],
                row["sourceCount"],
                det,
            ])
    written.append(strip_long_path(os.path.abspath(q_path)))

    return written


def render_html(model: Dict[str, Any], out_dir: str) -> str:
    """Render a 100% offline 3-pane Interactive Visual Tree Explorer HTML report."""
    path = os.path.join(out_dir, "report.html")
    os.makedirs(long_path(out_dir), exist_ok=True)
    meta = model["meta"]
    if not meta.get("projectRelPrefix") and meta.get("projectDir"):
        meta["projectRelPrefix"] = _compute_rel_prefix(meta["projectDir"], out_dir)
    if meta.get("memorialRelPath") is None and meta.get("projectDir") and meta.get("memorialPath"):
        meta["memorialRelPath"] = _compute_memorial_rel_path(meta["projectDir"], meta["memorialPath"])
    title = html.escape(f"Project Audit Explorer - {meta.get('projectName', '')} ({meta.get('scope', '')})")
    if meta.get("projectRelPrefix"):
        html_model = copy.deepcopy(model)
        _strip_abs_paths_for_portable_html(html_model, meta.get("projectDir", ""))
    else:
        html_model = model
    embedded_json = json.dumps(html_model, ensure_ascii=False).replace("</", "<\\/")

    html_doc = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{
    --bg: #f1f5f9; --card: #ffffff; --border: #cbd5e1; --soft: #e2e8f0;
    --text: #0f172a; --muted: #475569; --accent: #1d4ed8; --accent-soft: #dbeafe;
    --ok: #16a34a; --warn: #d97706; --crit: #dc2626; --high: #ea580c; --info: #0284c7;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{ height: 100%; margin: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); }}
  body {{ display: flex; flex-direction: column; overflow: hidden; }}
  header {{ background: #0f172a; color: #f8fafc; padding: 10px 18px; display: flex; align-items: center; gap: 14px; flex-wrap: wrap; border-bottom: 1px solid #1e293b; flex-shrink: 0; }}
  .brand {{ display: flex; align-items: center; gap: 10px; }}
  .brand h1 {{ margin: 0; font-size: 16px; font-weight: 700; }}
  .pill-meta {{ font-size: 11px; padding: 2px 8px; border-radius: 999px; background: #1e293b; color: #93c5fd; border: 1px solid #334155; }}
  .kpis {{ display: flex; gap: 6px; margin-left: auto; flex-wrap: wrap; }}
  .kpi-btn {{ border: 1px solid #334155; background: #1e293b; color: #f8fafc; border-radius: 8px; padding: 5px 10px; cursor: pointer; font-size: 12px; display: flex; align-items: center; gap: 6px; }}
  .kpi-btn:hover {{ border-color: #60a5fa; }}
  .kpi-btn strong {{ font-size: 13px; }}
  .workspace {{ flex: 1; display: grid; grid-template-columns: 300px 6px 1fr 6px 340px; min-height: 0; }}
  @media (max-width: 1100px) {{
    body {{ overflow: auto; }}
    .workspace {{ grid-template-columns: 1fr; height: auto; }}
    .pane-splitter {{ display: none; }}
  }}
  .pane-splitter {{ background: var(--border); cursor: col-resize; user-select: none; transition: background 0.15s; z-index: 4; }}
  .pane-splitter:hover, .pane-splitter.dragging {{ background: #3b82f6; }}
  .pane {{ display: flex; flex-direction: column; min-height: 0; min-width: 0; background: var(--card); }}
  .pane:last-child {{ border-right: none; background: #f8fafc; }}
  .pane-head {{ padding: 10px 12px; border-bottom: 1px solid var(--soft); background: #f8fafc; flex-shrink: 0; }}
  .pane-body {{ flex: 1; overflow-y: auto; padding: 12px; }}
  .search-row {{ display: flex; flex-direction: column; gap: 8px; }}
  input[type="search"] {{ width: 100%; padding: 7px 10px; border: 1px solid var(--border); border-radius: 6px; font-size: 13px; background: #fff; }}
  .chk-row {{ display: flex; align-items: center; justify-content: space-between; font-size: 12px; color: var(--muted); }}
  details.tree-sec {{ margin: 1px 0; border: 0; background: transparent; }}
  details.tree-sec > summary, details.area-node > summary {{ list-style: none; cursor: pointer; user-select: none; border-radius: 4px; display: flex; align-items: center; gap: 6px; padding: 4px 6px; font-size: 12.5px; color: #1e293b; border: 1px solid transparent; }}
  details.tree-sec > summary::-webkit-details-marker, details.area-node > summary::-webkit-details-marker {{ display: none; }}
  details.tree-sec > summary {{ font-weight: 600; }}
  details.tree-sec > summary:hover, details.area-node > summary:hover {{ background: #e5f3ff; }}
  details.tree-sec > summary::before, details.area-node > summary::before {{ content: "› 📁"; font-size: 13px; color: #64748b; flex-shrink: 0; letter-spacing: 2px; }}
  details.tree-sec[open] > summary::before, details.area-node[open] > summary::before {{ content: "⌄ 📂"; color: #2563eb; }}
  details.tree-sec > summary > span:last-child {{ margin-left: auto; font-size: 11px; color: var(--muted); font-weight: 500; }}
  .tree-list, details.area-node > div {{ margin-left: 13px; padding: 1px 0 2px 8px; border-left: 1px solid #e2e8f0; }}
  details.area-node {{ margin: 1px 0; }}
  .area-top {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; font-weight: 500; flex: 1; min-width: 0; }}
  .area-title {{ display: none; }}
  .node-btn {{ width: 100%; text-align: left; border: 1px solid transparent; background: transparent; padding: 3px 6px; border-radius: 4px; cursor: pointer; font-size: 12px; display: flex; align-items: center; gap: 6px; color: var(--text); }}
  .node-btn:hover {{ background: #e5f3ff; }}
  .node-btn.active {{ background: #cce8ff; border-color: #99d1ff; color: #0f172a; font-weight: 600; }}
  .dot {{ width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }}
  .dot-OK {{ background: var(--ok); }}
  .dot-LAYOUT_ONLY {{ background: var(--warn); }}
  .dot-LIST_ONLY {{ background: var(--info); }}
  .dot-SINGLE_DOC {{ background: #64748b; }}
  .dot-CRITICAL, .dot-MISSING {{ background: var(--crit); }}
  .dot-HIGH {{ background: var(--high); }}
  .dot-MEDIUM {{ background: var(--warn); }}
  .node-sub {{ font-size: 11px; color: var(--muted); margin-left: auto; max-width: 125px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; color: #fff; }}
  .b-OK, .b-MATCHED {{ background: var(--ok); }}
  .b-LAYOUT_ONLY, .b-MEDIUM {{ background: var(--warn); }}
  .b-LIST_ONLY, .b-INFO {{ background: var(--info); }}
  .b-SINGLE_DOC, .b-SCOPE_LABEL {{ background: #64748b; }}
  .b-CRITICAL, .b-MISSING {{ background: var(--crit); }}
  .b-HIGH {{ background: var(--high); }}
  .card {{ border: 1px solid var(--soft); border-radius: 8px; padding: 14px; margin-bottom: 12px; background: #fff; }}
  .card h2 {{ margin: 0 0 6px; font-size: 18px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
  .card h3 {{ margin: 0 0 8px; font-size: 14px; color: #334155; }}
  .muted {{ color: var(--muted); font-size: 13px; }}
  .flow {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; margin-top: 10px; }}
  .flow-box {{ border: 1px solid var(--soft); border-radius: 6px; padding: 9px; background: #f8fafc; }}
  .flow-box .fl-lbl {{ font-size: 11px; font-weight: 700; text-transform: uppercase; color: var(--muted); margin-bottom: 4px; }}
  .ev-item {{ border: 1px solid var(--soft); border-radius: 7px; padding: 10px 12px; margin-bottom: 8px; background: #f8fafc; }}
  .ev-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }}
  .ev-snip {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; background: #fff; border: 1px solid var(--soft); padding: 7px 9px; border-radius: 5px; word-break: break-word; }}
  .btn-link {{ display: inline-flex; align-items: center; gap: 4px; padding: 4px 9px; border-radius: 5px; background: var(--accent); color: #fff; text-decoration: none; font-size: 11px; font-weight: 600; }}
  .btn-link:hover {{ background: #1e40af; }}
  .btn-sheet {{ display: inline-flex; align-items: center; gap: 3px; padding: 4px 8px; border-radius: 5px; border: 1px solid #dc2626; background: #fef2f2; color: #b91c1c; font-size: 11px; font-weight: 600; cursor: pointer; }}
  .btn-sheet:hover {{ background: #fee2e2; }}
  .thumb-actions {{ display: inline-flex; align-items: center; gap: 5px; flex-wrap: wrap; }}
  .chip {{ display: inline-flex; align-items: center; gap: 5px; border: 1px solid var(--border); background: #fff; border-radius: 999px; padding: 3px 9px; font-size: 12px; cursor: pointer; margin: 2px; }}
  .chip:hover {{ border-color: var(--accent); background: var(--accent-soft); }}
  code {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; background: #f1f5f9; padding: 1px 5px; border-radius: 4px; }}
  .gallery-grid {{ display: flex; flex-direction: column; gap: 10px; }}
  .thumb-card {{ border: 1px solid var(--border); border-radius: 7px; overflow: hidden; background: #fff; cursor: pointer; }}
  .thumb-card:hover {{ border-color: var(--accent); box-shadow: 0 2px 8px rgba(15,23,42,.1); }}
  .thumb-card img {{ width: 100%; height: auto; display: block; background: #fff; }}
  .thumb-cap {{ padding: 7px 9px; font-size: 11px; color: var(--muted); border-top: 1px solid var(--soft); display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; }}
  .empty {{ padding: 22px; text-align: center; color: var(--muted); font-size: 13px; border: 1px dashed var(--border); border-radius: 8px; background: #fff; }}
  .val-bar {{ border: 1px solid #cbd5e1; border-radius: 8px; padding: 12px; background: #f8fafc; margin-top: 10px; }}
  .val-btns {{ display: flex; gap: 6px; flex-wrap: wrap; margin: 8px 0; }}
  .val-btn {{ border: 1px solid var(--border); background: #fff; padding: 6px 11px; border-radius: 6px; cursor: pointer; font-size: 12px; font-weight: 600; }}
  .val-btn:hover {{ border-color: var(--accent); }}
  .val-btn.sel-VALIDADO {{ background: #dcfce7; border-color: #16a34a; color: #166534; }}
  .val-btn.sel-REVISAR {{ background: #fef3c7; border-color: #d97706; color: #92400e; }}
  .val-btn.sel-REJEITAR {{ background: #fee2e2; border-color: #dc2626; color: #991b1b; }}
  .val-note {{ width: 100%; padding: 7px 10px; border: 1px solid var(--border); border-radius: 6px; font-size: 13px; }}
  .export-btn {{ border: 1px solid #22c55e; background: #166534; color: #fff; border-radius: 8px; padding: 5px 11px; cursor: pointer; font-size: 12px; font-weight: 700; }}
  .export-btn:hover {{ background: #15803d; }}
  .mode-switch {{ display: flex; gap: 6px; }}
  .mode-btn {{ border: 1px solid #334155; background: #1e293b; color: #cbd5e1; border-radius: 8px; padding: 5px 11px; cursor: pointer; font-size: 12px; font-weight: 700; }}
  .mode-btn.active {{ background: #2563eb; border-color: #60a5fa; color: #fff; }}
  .bom7002-view {{ flex: 1; display: none; grid-template-columns: 1fr 6px 420px; min-height: 0; }}
  .bom7002-view.active {{ display: grid; }}
  .hookup-view {{ flex: 1; display: none; grid-template-columns: 1fr 6px 430px; min-height: 0; }}
  .hookup-view.active {{ display: grid; }}
  .b-FALTANDO {{ background: #dc2626; }}
  .b-A_MAIS, .b-FORA_SPEC, .b-ERRO_ZH {{ background: #ea580c; }}
  .b-LINDE {{ background: #64748b; }}
  .dot-FALTANDO {{ background: #dc2626; }}
  .dot-A_MAIS, .dot-FORA_SPEC, .dot-ERRO_ZH {{ background: #ea580c; }}
  .dot-LINDE {{ background: #64748b; }}
  .graph-view {{ flex: 1; display: none; grid-template-columns: 1fr 6px 380px; min-height: 0; }}
  .graph-view.active {{ display: grid; }}
  .plan2d-view {{ flex: 1; display: none; grid-template-columns: 280px 6px 1fr 6px 360px; min-height: 0; }}
  .plan2d-view.active {{ display: grid; }}
  @media (max-width: 1100px) {{ .bom7002-view.active, .hookup-view.active, .graph-view.active, .plan2d-view.active {{ grid-template-columns: 1fr; height: auto; }} }}
  .p2d-active-pill {{ font-size: 12px; font-weight: 700; color: #0f172a; background: #e0f2fe; border: 1px solid #93c5fd; border-radius: 6px; padding: 4px 9px; white-space: nowrap; }}
  .p2d-doc-sub {{ font-size: 10.5px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; display: block; margin-top: 1px; font-weight: 400; }}
  .p2d-viewport {{ flex: 1; position: relative; overflow: hidden; background: #1e293b; cursor: grab; user-select: none; min-height: 360px; }}
  .p2d-viewport.dragging {{ cursor: grabbing; }}
  .p2d-stage {{ position: absolute; left: 0; top: 0; transform-origin: 0 0; line-height: 0; background: #fff; box-shadow: 0 8px 28px rgba(0,0,0,.45); }}
  .p2d-stage img {{ display: block; max-width: none; pointer-events: none; user-select: none; image-rendering: auto; }}
  .p2d-hotspots {{ position: absolute; inset: 0; pointer-events: none; }}
  .p2d-hotspots.hide-boxes .p2d-spot:not(.selected):not(.match) {{ opacity: 0; border-color: transparent; background: transparent; }}
  .p2d-spot {{ position: absolute; pointer-events: auto; box-sizing: border-box; padding: 0; border: 1px solid #16a34a; background: rgba(22, 163, 74, 0.12); border-radius: 2px; cursor: pointer; min-width: 6px; min-height: 4px; transition: box-shadow 0.12s, background 0.12s; }}
  .p2d-spot:hover {{ z-index: 15; border-width: 1.5px; background: rgba(37, 99, 235, 0.22); box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.45); }}
  .p2d-spot.st-OK {{ border-color: #16a34a; background: rgba(22, 163, 74, 0.12); }}
  .p2d-spot.st-LAYOUT_ONLY {{ border-color: #ea580c; background: rgba(234, 88, 12, 0.16); }}
  .p2d-spot.st-LIST_ONLY {{ border-color: #2563eb; background: rgba(37, 99, 235, 0.12); }}
  .p2d-spot.st-SINGLE_DOC {{ border-color: #64748b; background: rgba(100, 116, 139, 0.12); }}
  .p2d-spot.st-FALTANDO {{ border-color: #dc2626; background: rgba(220, 38, 38, 0.18); border-width: 1.5px; }}
  .p2d-spot.st-A_MAIS, .p2d-spot.st-FORA_SPEC, .p2d-spot.st-ERRO_ZH {{ border-color: #ea580c; background: rgba(234, 88, 12, 0.18); border-width: 1.5px; }}
  .p2d-spot.st-LINDE {{ border-color: #64748b; background: rgba(100, 116, 139, 0.16); border-style: dashed; }}
  .p2d-spot.st-CABLE, .p2d-spot.spot-CABLE {{ min-width: 0; min-height: 0; border-color: #7c3aed; background: rgba(124, 58, 237, 0.12); }}
  .b-CABLE, .dot-CABLE {{ background: #7c3aed; }}
  .p2d-spot.st-SECTION, .p2d-spot.spot-SECTION {{ min-width: 14px; min-height: 14px; border: 1.5px solid #0891b2; background: rgba(8, 145, 178, 0.16); border-radius: 999px; }}
  .b-SECTION, .dot-SECTION {{ background: #0891b2; }}
  .p2d-spot.st-ORPHAN_CABLE, .p2d-spot.spot-ORPHAN_CABLE {{ min-width: 0; min-height: 0; border: 1px dashed #d97706; background: rgba(245, 158, 11, 0.14); }}
  .b-ORPHAN_CABLE, .dot-ORPHAN_CABLE {{ background: #d97706; }}
  .p2d-spot.match {{ z-index: 18; border-color: #f59e0b; background: rgba(245, 158, 11, 0.28); box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.55); }}
  .p2d-spot.selected {{ z-index: 25; border: 2px solid #dc2626; background: rgba(254, 240, 138, 0.34); box-shadow: 0 0 0 4px rgba(220, 38, 38, 0.45); animation: p2dSelPulse 2.2s ease-in-out infinite; }}
  .p2d-label {{ position: absolute; left: 50%; bottom: calc(100% + 4px); transform: translateX(-50%); background: #0f172a; color: #fff; font-size: 11px; font-weight: 700; padding: 2px 6px; border-radius: 4px; white-space: nowrap; pointer-events: none; box-shadow: 0 2px 6px rgba(0,0,0,.35); }}
  @keyframes p2dSelPulse {{
    0%, 100% {{ box-shadow: 0 0 0 3px rgba(220, 38, 38, 0.55); }}
    50% {{ box-shadow: 0 0 0 9px rgba(220, 38, 38, 0.18); }}
  }}
  .g-stage {{ flex: 1; position: relative; min-height: 360px; background: #f8fafc; overflow: hidden; }}
  .g-stage canvas {{ width: 100%; height: 100%; display: block; cursor: grab; }}
  .g-stage canvas.dragging {{ cursor: grabbing; }}
  .g-stage canvas.pointer {{ cursor: pointer; }}
  .g-legend {{ padding: 7px 12px; border-top: 1px solid var(--soft); background: #fff; display: flex; gap: 6px; flex-wrap: wrap; align-items: center; font-size: 11.5px; flex-shrink: 0; }}
  .g-leg-btn {{ display: inline-flex; align-items: center; gap: 5px; border: 1px solid var(--border); background: #fff; border-radius: 999px; padding: 3px 9px; font-size: 11.5px; font-weight: 600; cursor: pointer; color: #334155; }}
  .g-leg-btn.off {{ opacity: .4; text-decoration: line-through; }}
  .g-swatch {{ width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; }}
  .g-stats {{ margin-left: auto; color: var(--muted); font-size: 11.5px; }}
  .toast {{ position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%); background: #0f172a; color: #f8fafc; padding: 9px 16px; border-radius: 8px; font-size: 13px; font-weight: 600; box-shadow: 0 4px 16px rgba(15,23,42,.35); opacity: 0; pointer-events: none; transition: opacity 0.2s; z-index: 10000; max-width: 90vw; text-align: center; }}
  .toast.show {{ opacity: 1; }}
  .crumb-bar {{ display: flex; align-items: center; gap: 4px; flex-wrap: wrap; font-size: 13px; }}
  .crumb-back {{ border: 1px solid var(--border); background: #fff; color: var(--fg); border-radius: 6px; padding: 2px 7px; cursor: pointer; font-size: 12px; margin-right: 4px; }}
  .crumb-back:hover:not(:disabled) {{ background: #eff6ff; border-color: #93c5fd; color: #1d4ed8; }}
  .crumb-back:disabled {{ opacity: .4; cursor: default; }}
  .crumb-btn {{ border: 0; background: transparent; color: #334155; padding: 3px 7px; border-radius: 6px; cursor: pointer; font-size: 13px; font-weight: 500; }}
  .crumb-btn:hover {{ background: #e2e8f0; color: #0f172a; }}
  .crumb-sep {{ color: #94a3b8; font-size: 12px; user-select: none; }}
  .crumb-cur {{ font-weight: 700; color: #0f172a; padding: 3px 6px; }}
  .q-toolbar {{ padding: 10px 14px; border-bottom: 1px solid var(--soft); background: #f8fafc; display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
  .q-pill {{ border: 1px solid var(--border); background: #fff; padding: 5px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: pointer; color: var(--muted); }}
  .q-pill.active {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
  .q-table {{ width: 100%; min-width: 960px; table-layout: fixed; border-collapse: collapse; font-size: 12px; }}
  .q-table th, .q-table td {{ padding: 8px 10px; border-bottom: 1px solid var(--soft); text-align: left; vertical-align: top; overflow: hidden; text-overflow: ellipsis; }}
  .q-table th {{ background: #f1f5f9; position: sticky; top: 0; z-index: 2; font-weight: 700; color: #334155; cursor: pointer; user-select: none; white-space: nowrap; }}
  .q-table th:hover {{ background: #e2e8f0; }}
  .q-subtable {{ width: 100%; table-layout: fixed; border-collapse: collapse; font-size: 11px; margin-top: 6px; }}
  .q-subtable th, .q-subtable td {{ padding: 6px 7px; border-bottom: 1px solid var(--soft); text-align: left; vertical-align: top; overflow: hidden; text-overflow: ellipsis; }}
  .q-subtable th {{ position: relative; background: #f8fafc; cursor: pointer; user-select: none; white-space: nowrap; }}
  .sort-ind {{ font-size: 10px; margin-left: 4px; color: var(--accent); }}
  .col-resizer {{ position: absolute; right: 0; top: 0; bottom: 0; width: 6px; cursor: col-resize; z-index: 3; }}
  .col-resizer:hover {{ background: rgba(37, 99, 235, 0.25); }}
  .q-table tr {{ cursor: pointer; }}
  .q-table tr:hover td {{ background: #f8fafc; }}
  .q-table tr.selected td {{ background: var(--accent-soft); }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; font-weight: 700; }}
  .b-QUANTIFICADO {{ background: var(--ok); }}
  .b-QUANTIFICADO_SEM_MEMORIAL {{ background: var(--high); }}
  .b-USO_SEM_QTD {{ background: var(--info); }}
  .b-SEM_OCORRENCIA {{ background: #64748b; }}
  .lightbox {{ position: fixed; inset: 0; background: rgba(15,23,42,.88); display: none; align-items: center; justify-content: center; z-index: 9999; padding: 18px; }}
  .lightbox.open {{ display: flex; }}
  .lb-inner {{ max-width: 96vw; max-height: 94vh; width: 92vw; background: #fff; border-radius: 8px; overflow: hidden; display: flex; flex-direction: column; }}
  .lb-bar {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 14px; background: #0f172a; color: #f8fafc; font-size: 13px; flex-wrap: wrap; }}
  .lb-actions {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; flex-shrink: 0; }}
  .lb-btn {{ border: 1px solid #475569; background: #1e293b; color: #e2e8f0; padding: 4px 9px; border-radius: 5px; cursor: pointer; font-size: 11.5px; font-weight: 600; }}
  .lb-btn:hover {{ background: #334155; }}
  .lb-btn.active {{ background: #2563eb; border-color: #60a5fa; color: #fff; }}
  .lb-btn-pulse {{ border-color: #ef4444; background: #991b1b; color: #fff; }}
  .lb-btn-pulse:hover {{ background: #b91c1c; }}
  .lb-close {{ border: none; background: #334155; color: #fff; padding: 4px 10px; border-radius: 5px; cursor: pointer; font-weight: 600; }}
  .lb-viewport {{ flex: 1; overflow: auto; background: #1e293b; display: flex; align-items: center; justify-content: center; padding: 12px; min-height: 55vh; max-height: 84vh; }}
  .lb-viewport.sheet-mode {{ display: block; text-align: center; }}
  .lb-viewport #lbImg {{ max-width: 90vw; max-height: 80vh; object-fit: contain; display: block; background: #fff; margin: auto; }}
  .lb-sheet-wrap {{ position: relative; display: inline-block; background: #fff; line-height: 0; }}
  .lb-sheet-wrap img {{ display: block; max-width: none; height: auto; }}
  .lb-pulse-box {{ position: absolute; pointer-events: none; box-sizing: border-box; border: 3px solid #dc2626; border-radius: 4px; background: rgba(254, 240, 138, 0.30); min-width: 26px; min-height: 26px; transform: translate(-50%, -50%); opacity: 0; }}
  .lb-pulse-box.pulsing {{ animation: lbPulseRing 5s ease-out forwards; }}
  @keyframes lbPulseRing {{
    0%   {{ opacity: 1; box-shadow: 0 0 0 0 rgba(220, 38, 38, 0.85), 0 0 14px rgba(220, 38, 38, 0.65); }}
    12%  {{ opacity: 1; box-shadow: 0 0 0 10px rgba(220, 38, 38, 0.15), 0 0 18px rgba(220, 38, 38, 0.5); }}
    25%  {{ opacity: 1; box-shadow: 0 0 0 0 rgba(220, 38, 38, 0.85), 0 0 14px rgba(220, 38, 38, 0.65); }}
    38%  {{ opacity: 1; box-shadow: 0 0 0 10px rgba(220, 38, 38, 0.15), 0 0 18px rgba(220, 38, 38, 0.5); }}
    52%  {{ opacity: 1; box-shadow: 0 0 0 0 rgba(220, 38, 38, 0.85), 0 0 14px rgba(220, 38, 38, 0.65); }}
    66%  {{ opacity: 1; box-shadow: 0 0 0 10px rgba(220, 38, 38, 0.15), 0 0 18px rgba(220, 38, 38, 0.5); }}
    82%  {{ opacity: 0.9; box-shadow: 0 0 0 4px rgba(220, 38, 38, 0.35); }}
    100% {{ opacity: 0; box-shadow: 0 0 0 12px rgba(220, 38, 38, 0); }}
  }}
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>{title}</h1>
    <span class="pill-meta" id="profileBadge"></span>
  </div>
  <div class="mode-switch">
    <button class="mode-btn active" data-mode="explorer">🌳 Explorador por Área</button>
    <button class="mode-btn" data-mode="bom7002">📋 Lista de Materiais (7002 + Quantidades)</button>
    <button class="mode-btn" data-mode="hookup" id="hookupModeBtn">🔧 Tubing &amp; Mecânica</button>
    <button class="mode-btn" data-mode="graph">🕸️ Grafo de Links</button>
    <button class="mode-btn" data-mode="plan2d">🗺️ Planta 2D</button>
  </div>
  <div class="kpis" id="kpiBar"></div>
  <button class="kpi-btn" id="valProgressPill" title="Itens do Memorial validados manualmente"><span>Validados</span><strong id="valCount">0</strong></button>
  <button class="export-btn" id="exportValBtn">Exportar Validação (Excel)</button>
</header>
<div class="workspace" id="explorerView">
  <aside class="pane">
    <div class="pane-head">
      <div class="search-row">
        <input type="search" id="treeSearch" placeholder="Filtrar TAG, código, área, documento...">
        <div class="chk-row">
          <label><input type="checkbox" id="onlyPending"> Só pendências</label>
          <button type="button" class="crumb-back" id="collapseTreeBtn" style="margin:0" title="Fechar todos os grupos da árvore">Comprimir tudo</button>
          <span id="treeCount"></span>
        </div>
      </div>
    </div>
    <div class="pane-body" id="treeContainer"></div>
  </aside>
  <div class="pane-splitter" id="expSplitLeft" title="Arraste para redimensionar"></div>
  <main class="pane">
    <div class="pane-head"><div class="crumb-bar" id="centerBreadcrumb"></div><span id="centerTitle" style="display:none"></span></div>
    <div class="pane-body" id="centerPane"></div>
  </main>
  <div class="pane-splitter" id="expSplitRight" title="Arraste para redimensionar"></div>
  <aside class="pane">
    <div class="pane-head"><strong>Relacionados &amp; Evidências Visuais</strong></div>
    <div class="pane-body" id="rightPane"></div>
  </aside>
</div>
<div class="bom7002-view" id="bom7002View">
  <section class="pane">
    <div class="q-toolbar">
      <button class="q-pill active" data-qfilter="all">Todos (<span id="qAllCount">0</span>)</button>
      <button class="q-pill" data-qfilter="quant">Só Quantificados (&gt;0)</button>
      <button class="q-pill" data-qfilter="no_mem">Sem Cadastro no 7002</button>
      <input type="search" id="qSearch" placeholder="Filtrar item, código, descrição, família..." style="flex:1;min-width:200px;">
      <button class="export-btn" id="exportQuantBtn">Exportar Lista Quantificada (Excel)</button>
    </div>
    <div class="pane-body" style="padding:0;" id="qTableWrap"></div>
  </section>
  <div class="pane-splitter" id="bomSplitter" title="Arraste para redimensionar"></div>
  <aside class="pane">
    <div class="pane-head"><strong id="qDetailTitle">Detalhamento de Quantidades (&amp;CR-E-LB 7002)</strong></div>
    <div class="pane-body" id="qDetailPane"><div class="empty">Clique em qualquer item da tabela para ver a composição de quantidades por documento e validar.</div></div>
  </aside>
</div>
<div class="hookup-view" id="hookupView">
  <section class="pane">
    <div class="q-toolbar" id="hkToolbar">
      <button class="q-pill active" data-hkfilter="all">Todos (<span id="hkAllCount">0</span>)</button>
      <button class="q-pill" data-hkfilter="FALTANDO">Faltando na Solo (<span id="hkMissCount">0</span>)</button>
      <button class="q-pill" data-hkfilter="DIFF">A Mais / Fora Spec (<span id="hkDiffCount">0</span>)</button>
      <button class="q-pill" data-hkfilter="OK">OK (<span id="hkOkCount">0</span>)</button>
      <button class="q-pill" data-hkfilter="O2">Só Limpeza O2</button>
      <input type="search" id="hkSearch" placeholder="Filtrar item, código Swagelok, lote, descrição..." style="flex:1;min-width:180px;">
      <button class="export-btn" id="exportHkBtn">Exportar Tubing &amp; Mecânica (Excel)</button>
    </div>
    <div class="pane-body" style="padding:0;" id="hkTableWrap"></div>
  </section>
  <div class="pane-splitter" id="hookupSplitter" title="Arraste para redimensionar"></div>
  <aside class="pane">
    <div class="pane-head"><strong id="hkDetailTitle">Inspetor Tubing &amp; Mecânica (ZH vs Solo vs LP 1003)</strong></div>
    <div class="pane-body" id="hkDetailPane"><div class="empty">Clique em qualquer item para ver a comparação Solo vs LP 1003 vs ZH 8001/8002 e saltar direto para o desenho 2D.</div></div>
  </aside>
</div>
<div class="graph-view" id="graphView">
  <section class="pane">
    <div class="q-toolbar">
      <button class="q-pill active" data-glens="docs">Mapa de Documentos</button>
      <button class="q-pill" data-glens="ego">Vizinhança (1-hop)</button>
      <button class="q-pill" id="gOnlyMissingBtn" title="Mostrar apenas documentos ligados a faltantes">Só com faltantes</button>
      <input type="search" id="gSearch" placeholder="Buscar doc, TAG, código 7002 (Enter para focar)..." style="flex:1;min-width:190px;">
      <button type="button" class="crumb-back" id="gZoomOut" title="Reduzir zoom">−</button>
      <button type="button" class="crumb-back" id="gZoomFit" title="Ajustar grafo na tela">Ajustar</button>
      <button type="button" class="crumb-back" id="gZoomIn" title="Ampliar zoom">+</button>
    </div>
    <div class="g-stage" id="gStage"><canvas id="graphCanvas"></canvas></div>
    <div class="g-legend" id="gLegend">
      <button type="button" class="g-leg-btn" data-gtype="area"><span class="g-swatch" style="background:#2563eb"></span>Área</button>
      <button type="button" class="g-leg-btn" data-gtype="lc"><span class="g-swatch" style="background:#16a34a"></span>LC</button>
      <button type="button" class="g-leg-btn" data-gtype="typical"><span class="g-swatch" style="background:#7c3aed"></span>Típico</button>
      <button type="button" class="g-leg-btn" data-gtype="other"><span class="g-swatch" style="background:#0d9488"></span>Outro</button>
      <button type="button" class="g-leg-btn" data-gtype="missing"><span class="g-swatch" style="background:#dc2626"></span>Faltante</button>
      <span class="g-stats" id="gStats"></span>
    </div>
  </section>
  <div class="pane-splitter" id="graphSplitter" title="Arraste para redimensionar"></div>
  <aside class="pane">
    <div class="pane-head"><strong id="gDetailTitle">Inspetor do Grafo</strong></div>
    <div class="pane-body" id="gDetailPane"><div class="empty">Clique em qualquer nó do grafo para ver conexões e abrir no Explorador. Duplo clique foca a vizinhança (1-hop).</div></div>
  </aside>
</div>
<div class="plan2d-view" id="plan2dView">
  <aside class="pane">
    <div class="pane-head">
      <div class="search-row">
        <input type="search" id="p2dTreeSearch" placeholder="Filtrar planta, disciplina, pasta...">
        <div class="chk-row">
          <button type="button" class="crumb-back" id="p2dCollapseBtn" style="margin:0" title="Fechar todas as pastas">Comprimir tudo</button>
          <span id="p2dTreeCount"></span>
        </div>
      </div>
    </div>
    <div class="pane-body" id="p2dTreeContainer"></div>
  </aside>
  <div class="pane-splitter" id="planSplitLeft" title="Arraste para redimensionar"></div>
  <main class="pane">
    <div class="q-toolbar">
      <span class="p2d-active-pill" id="p2dActiveBadge">—</span>
      <input type="search" id="p2dSearch" placeholder="Localizar TAG na planta..." style="flex:1;min-width:150px;">
      <button type="button" class="q-pill active" data-p2dfilter="all">Todos</button>
      <button type="button" class="q-pill" data-p2dfilter="OK">OK</button>
      <button type="button" class="q-pill" data-p2dfilter="orphan">Órfãos</button>
      <button type="button" class="q-pill" data-p2dfilter="CABLE">Cabos</button>
      <button type="button" class="q-pill" data-p2dfilter="SECTION">Cortes/Vistas</button>
      <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;color:var(--muted);cursor:pointer"><input type="checkbox" id="p2dShowBoxes" checked> Mostrar caixas</label>
      <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;color:var(--muted);cursor:pointer"><input type="checkbox" id="p2dShowCables" checked> Mostrar cabos</label>
      <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;color:var(--muted);cursor:pointer"><input type="checkbox" id="p2dShowSections" checked> Mostrar cortes</label>
      <button type="button" class="crumb-back" id="p2dZoomOut" title="Reduzir zoom">−</button>
      <button type="button" class="crumb-back" id="p2dZoomFit" title="Ajustar planta na tela">Ajustar</button>
      <button type="button" class="crumb-back" id="p2dZoomIn" title="Ampliar zoom">+</button>
      <span id="p2dZoomPct" class="muted" style="font-size:11.5px;min-width:38px;text-align:right">100%</span>
    </div>
    <div class="p2d-viewport" id="p2dViewport">
      <div class="p2d-stage" id="p2dStage">
        <img id="p2dImg" draggable="false" alt="Planta 2D">
        <div class="p2d-hotspots" id="p2dHotspots"></div>
      </div>
    </div>
    <div class="g-legend">
      <span style="display:inline-flex;align-items:center;gap:5px"><span class="g-swatch" style="background:#16a34a"></span>OK</span>
      <span style="display:inline-flex;align-items:center;gap:5px"><span class="g-swatch" style="background:#ea580c"></span>Órfão / Layout-Only</span>
      <span style="display:inline-flex;align-items:center;gap:5px"><span class="g-swatch" style="background:#2563eb"></span>List-Only</span>
      <span style="display:inline-flex;align-items:center;gap:5px"><span class="g-swatch" style="background:#7c3aed"></span>Cabo / Circuito (LC)</span>
      <span style="display:inline-flex;align-items:center;gap:5px"><span class="g-swatch" style="background:#d97706"></span>Cabo Órfão (sem LC)</span>
      <span style="display:inline-flex;align-items:center;gap:5px"><span class="g-swatch" style="background:#0891b2"></span>Corte / Vista</span>
      <span style="display:inline-flex;align-items:center;gap:5px"><span class="g-swatch" style="background:#f59e0b"></span>Busca</span>
      <span class="g-stats" id="p2dStats"></span>
    </div>
  </main>
  <div class="pane-splitter" id="planSplitRight" title="Arraste para redimensionar"></div>
  <aside class="pane">
    <div class="pane-head"><strong id="p2dDetailTitle">Inspetor da Planta 2D</strong></div>
    <div class="pane-body" id="p2dDetailPane"><div class="empty">Clique em qualquer TAG destacado na planta 2D para ver toda a documentação, cabos, materiais e recortes.</div></div>
  </aside>
</div>
<div class="toast" id="toast"></div>
<div class="lightbox" id="lightbox">
  <div class="lb-inner">
    <div class="lb-bar">
      <span id="lbCaption"></span>
      <div class="lb-actions">
        <button type="button" class="lb-btn active" id="lbModeCrop" style="display:none">Recorte</button>
        <button type="button" class="lb-btn" id="lbModeSheet" style="display:none">Folha inteira</button>
        <button type="button" class="lb-btn lb-btn-pulse" id="lbPulseBtn" style="display:none">Destacar (5s)</button>
        <button type="button" class="lb-btn" id="lbZoomOut" style="display:none" title="Reduzir zoom">−</button>
        <button type="button" class="lb-btn" id="lbZoomReset" style="display:none" title="Ajustar à janela">100%</button>
        <button type="button" class="lb-btn" id="lbZoomIn" style="display:none" title="Ampliar zoom">+</button>
        <a id="lbPdfLink" class="btn-link" target="_blank" data-open-inline="1" style="display:none">Abrir PDF</a>
        <button type="button" class="lb-close" id="lbClose">Fechar (Esc)</button>
      </div>
    </div>
    <div class="lb-viewport" id="lbViewport">
      <img id="lbImg" alt="Recorte ampliado">
      <div class="lb-sheet-wrap" id="lbSheetWrap" style="display:none">
        <img id="lbSheetImg" alt="Folha inteira">
        <div id="lbPulseBox" class="lb-pulse-box"></div>
      </div>
    </div>
  </div>
</div>
<script id="report-data" type="application/json">{embedded_json}</script>
<script>
const MODEL = JSON.parse(document.getElementById("report-data").textContent);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
const normSearch = (s) => String(s ?? "")
  .normalize("NFD")
  .replace(/[\\u0300-\\u036f]/g, "")
  .toLowerCase();
const normCompact = (s) => normSearch(s).replace(/[^a-z0-9]+/g, "");
const matchesQuery = (haystack, rawQuery) => {{
  const q = normSearch(rawQuery).trim();
  if (!q) return true;
  const h = normSearch(haystack);
  const terms = q.split(/\\s+/).filter(Boolean);
  if (terms.every(t => h.includes(t))) return true;
  const hc = normCompact(haystack);
  return terms.every(t => {{
    const tc = t.replace(/[^a-z0-9]+/g, "");
    return tc ? hc.includes(tc) : true;
  }});
}};

const meta = MODEL.meta || {{}};
const resolveAbsPath = (obj) => {{
  if (obj && obj.absPath) return obj.absPath;
  const rp = obj && obj.rel_path;
  if (!rp || !meta.projectDir) return "";
  const sep = meta.projectDir.includes("\\\\") ? "\\\\" : "/";
  return meta.projectDir.replace(/[\\\\/]+$/, "") + sep + rp.replace(/^[\\\\/]+/, "");
}};
const getExt = (p) => {{
  const m = String(p || "").match(/(\\.[A-Za-z0-9]+)(?:#.*)?$/);
  return m ? m[1].toLowerCase() : "";
}};
const openBtn = (relPath, fileUri, absPath, label, cls = "btn-link", page = null, inlinePdf = false) => {{
  const rp = relPath || "";
  const ap = absPath || "";
  const ext = getExt(rp || ap || fileUri);
  const isInline = inlinePdf || ext === ".pdf";
  const href = resolveRelHref(rp, page, fileUri);
  return `<a class="${{cls}}" href="${{esc(href)}}" data-open-rel="${{esc(rp)}}" data-open-path="${{esc(ap)}}" data-open-ext="${{esc(ext)}}" data-open-inline="${{isInline ? "1" : ""}}" target="_blank">${{esc(label)}}</a>`;
}};
const encodeRelPath = (p) => String(p || "")
  .replace(/\\\\/g, "/")
  .replace(/^\\/+/, "")
  .split("/")
  .filter(Boolean)
  .map(encodeURIComponent)
  .join("/");
const getEffectiveRelPrefix = () => {{
  if (location.protocol === "file:" && meta.projectName) {{
    try {{
      const parts = decodeURIComponent(location.pathname || "").split("/").filter(Boolean);
      const dirs = parts.slice(0, -1);
      const target = normSearch(meta.projectName);
      let idx = -1;
      for (let i = dirs.length - 1; i >= 0; i--) {{
        if (normSearch(dirs[i]) === target) {{ idx = i; break; }}
      }}
      if (idx >= 0) {{
        const depth = dirs.length - 1 - idx;
        return depth === 0 ? "." : Array(depth).fill("..").join("/");
      }}
    }} catch {{}}
  }}
  return meta.projectRelPrefix || "";
}};
const effectiveRelPrefix = getEffectiveRelPrefix();
const resolveRelHref = (relPath, page, fallbackFileUri) => {{
  const enc = encodeRelPath(relPath);
  const hash = page ? ("#page=" + page) : "";
  if (enc) {{
    if (location.protocol.startsWith("http")) {{
      return "/project-file/" + enc + hash;
    }}
    if (effectiveRelPrefix) {{
      const pref = String(effectiveRelPrefix).replace(/\\\\/g, "/").replace(/\\/+$/, "");
      return (pref ? pref + "/" : "") + enc + hash;
    }}
  }}
  return fallbackFileUri || "";
}};
const pdfPageUrl = (relPath, fileUri, page, bbox) => {{
  const pg = page || 1;
  const enc = encodeRelPath(relPath);
  if (enc && location.protocol.startsWith("http") && bbox) {{
    return "/project-file/" + enc + "?highlight_page=" + pg + "&bbox=" + encodeURIComponent(bbox) + "#page=" + pg;
  }}
  return resolveRelHref(relPath, pg, fileUri);
}};
let toastTimer = null;
function showToast(msg) {{
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
}}
const m = MODEL.metrics || {{}};
const areas = MODEL.areasSummary || [];
const trace = MODEL.traceMatrix || [];
const cableTraces = MODEL.cableTraces || [];
const cableByTag = new Map(cableTraces.map(c => [c.tag, c]));
const audit = MODEL.catalogAudit;
const missingRefs = (MODEL.inventory && MODEL.inventory.missingDocRefs) || [];
const findings = MODEL.findings || [];

const traceByTag = new Map();
trace.forEach(t => {{
  traceByTag.set(t.tag, t);
  (t.aliases || []).forEach(al => traceByTag.set(al, t));
}});
const areaByRel = new Map(areas.map(a => [a.rel_path, a]));
const missingRefByCode = new Map(missingRefs.map(r => [r.docRef, r]));

const bomMissing = (audit && audit.missingFromMemorial) || [];
const bomCatalog = (audit && audit.catalogItems) || [];
const quantifiedBom = MODEL.quantifiedBom || [];
const docLinks = (audit && audit.docLinks) || {{}};
const bomMatched = (audit && audit.matchedInLCs) || [];
const bomDups = bomCatalog.filter(x => x.duplicateCount > 1);
const bomByKey = new Map();
bomMissing.forEach(x => bomByKey.set("MISSING:" + x.codigo, {{...x, status: "MISSING_FROM_MEMORIAL", kind: "missing"}}));
bomCatalog.forEach(x => bomByKey.set("CAT:" + x.codigo, {{...x, kind: "catalog"}}));

// LocalStorage interactive validation checklist
const VAL_STORAGE_KEY = `proj_bom_val::${{meta.projectName || "proj"}}::${{meta.scope || "ALL"}}`;
let valMap = {{}};
try {{ valMap = JSON.parse(localStorage.getItem(VAL_STORAGE_KEY) || "{{}}"); }} catch {{ valMap = {{}}; }}
function saveValMap() {{
  try {{ localStorage.setItem(VAL_STORAGE_KEY, JSON.stringify(valMap)); }} catch {{}}
  updateValCounter();
}}
function updateValCounter() {{
  const cnt = Object.values(valMap).filter(v => v && v.status).length;
  document.getElementById("valCount").textContent = String(cnt);
}}
function valIcon(code) {{
  const v = valMap[code];
  if (!v || !v.status) return "";
  if (v.status === "VALIDADO") return "✅ ";
  if (v.status === "REVISAR") return "⚠️ ";
  if (v.status === "REJEITAR") return "❌ ";
  return "";
}}
updateValCounter();

document.getElementById("profileBadge").textContent = `${{meta.profileUsed || "generic"}} · ${{meta.scope || "ALL"}}`;

const kpis = [
  ["Total TAGs", m.totalInstTags || 0, "all"],
  ["OK", m.tagsOk || 0, "ok"],
  ["Órfãos", m.tagsLayoutOnly || 0, "pending"],
  ["BOM Faltantes", m.lcCodesMissing || 0, "bom_missing"],
  ["Docs Faltantes", m.missingDocRefs || 0, "missing_docs"],
  ["Críticos", m.findingsCritical || 0, "overview"],
];
document.getElementById("kpiBar").innerHTML = kpis.map(([lbl, val, action]) =>
  `<button class="kpi-btn" data-kpi="${{action}}"><span>${{esc(lbl)}}</span><strong>${{esc(val)}}</strong></button>`
).join("");

let selected = {{ type: "overview", id: "overview" }};
let navHistory = [];
let lastAreaId = null;

function renderBreadcrumb() {{
  const bar = document.getElementById("centerBreadcrumb");
  if (!bar) return;
  const projLabel = meta.projectName || "Projeto";
  const crumbs = [{{ label: projLabel, type: "overview", id: "overview" }}];
  if (selected.type === "area") {{
    const a = areaByRel.get(selected.id);
    crumbs.push({{ label: "Áreas", type: "overview", id: "overview" }});
    crumbs.push({{ label: a ? `${{a.doc_code}}${{a.doc_title && a.doc_title !== a.doc_code ? " · " + a.doc_title.slice(0, 32) : ""}}` : selected.id, current: true }});
  }} else if (selected.type === "tag") {{
    const t = traceByTag.get(selected.id);
    let parentAreaObj = (lastAreaId && areaByRel.get(lastAreaId)) || null;
    if (parentAreaObj && t && !(t.areas || []).includes(parentAreaObj.doc_code)) parentAreaObj = null;
    if (!parentAreaObj && t && t.areas && t.areas.length) {{
      parentAreaObj = areas.find(a => a.doc_code === t.areas[0]) || null;
    }}
    crumbs.push({{ label: "Áreas", type: "overview", id: "overview" }});
    if (parentAreaObj) {{
      crumbs.push({{ label: parentAreaObj.doc_code, type: "area", id: parentAreaObj.rel_path }});
    }}
    crumbs.push({{ label: t ? t.tag : selected.id, current: true }});
  }} else if (selected.type === "bom") {{
    const it = bomByKey.get(selected.id);
    crumbs.push({{ label: "Lista de Materiais (7002)", mode: "bom7002" }});
    crumbs.push({{ label: it ? it.codigo : selected.id, current: true }});
  }} else if (selected.type === "missing") {{
    crumbs.push({{ label: "Documentos Faltantes", type: "overview", id: "overview" }});
    crumbs.push({{ label: selected.id, current: true }});
  }} else {{
    crumbs[0].current = true;
  }}
  const backHtml = `<button class="crumb-back" id="crumbBackBtn" ${{navHistory.length ? "" : "disabled"}} title="Voltar">◀</button>`;
  const trailHtml = crumbs.map((c, idx) => {{
    const sep = idx > 0 ? '<span class="crumb-sep">›</span>' : "";
    if (c.current) return `${{sep}}<span class="crumb-cur">${{esc(c.label)}}</span>`;
    if (c.mode) return `${{sep}}<button class="crumb-btn" data-crumb-mode="${{esc(c.mode)}}">${{esc(c.label)}}</button>`;
    return `${{sep}}<button class="crumb-btn" data-crumb-type="${{esc(c.type)}}" data-crumb-id="${{esc(c.id)}}">${{esc(c.label)}}</button>`;
  }}).join("");
  bar.innerHTML = backHtml + trailHtml;
}}

const openTreeKeys = new Set();

function syncTreeActive() {{
  document.querySelectorAll("#treeContainer .node-btn.active").forEach(el => el.classList.remove("active"));
  document.querySelectorAll("#treeContainer .node-btn[data-type][data-id]").forEach(el => {{
    if (el.dataset.type === selected.type && el.dataset.id === selected.id) el.classList.add("active");
  }});
}}

const DISC_LABELS = {{
  J: "J · Instrumentação / SDAI",
  E: "E · Elétrica",
  P: "P · Tubulação / Processo",
  L: "L · Layout / Civil",
  S: "S · Estrutura",
  A: "A · Geral / Administrativo",
}};
function docDisciplineLabel(code) {{
  const m = String(code || "").match(/&CR-([A-Z])-/i);
  if (m) {{
    const k = m[1].toUpperCase();
    return DISC_LABELS[k] || `${{k}} · Outros`;
  }}
  return "Outros";
}}
function areaGroupLabel(a) {{
  if (a && a.p2dGroup) return a.p2dGroup;
  const parts = String(a.rel_path || "").replace(/\\\\/g, "/").split("/").filter(Boolean);
  const dirs = parts.slice(0, -1);
  const discSeg = dirs.find(d => /^\\d{2}\\.\\s+/.test(d)) || dirs.find(d => /(ELETRIC|INSTRUMENT|INCEND|TUBUL|CIVIL|ESTRUT|PROCESS|ARQUIT)/i.test(d));
  return discSeg || docDisciplineLabel(a.doc_code);
}}

function renderTree() {{
  const tc = document.getElementById("treeContainer");
  const prevScroll = tc.scrollTop;
  const q = document.getElementById("treeSearch").value || "";
  const searching = Boolean(q.trim());
  const onlyPending = document.getElementById("onlyPending").checked;
  const detOpen = (key) => ((searching || openTreeKeys.has(key)) ? "open" : "");
  let shownNodes = 0;

  // 1. Áreas / Plantas (agrupadas por pasta de disciplina)
  const areaGroups = new Map();
  let matchedAreas = 0;
  for (const a of areas) {{
    const areaMatches = matchesQuery([a.doc_code, a.doc_title, a.rel_path].join(" "), q);
    const visibleTags = (a.tags || []).filter(t => {{
      if (onlyPending && t.status === "OK") return false;
      if (areaMatches) return true;
      return matchesQuery([t.tag, t.meaning].join(" "), q);
    }});
    if (!visibleTags.length && !(areaMatches && !onlyPending)) continue;
    matchedAreas++;
    shownNodes += visibleTags.length;
    const grp = areaGroupLabel(a);
    if (!areaGroups.has(grp)) areaGroups.set(grp, []);
    const aKey = "area:" + a.rel_path;
    areaGroups.get(grp).push(`<details class="area-node" data-tkey="${{esc(aKey)}}" ${{detOpen(aKey)}}>
      <summary data-select-area="${{esc(a.rel_path)}}">
        <div class="area-top"><span>${{esc(a.doc_code)}}</span><span class="badge b-${{a.orphanCount ? "LAYOUT_ONLY" : "OK"}}">${{a.okCount}} OK / ${{a.orphanCount}} órf.</span></div>
        <div class="area-title" title="${{esc(a.doc_title)}}">${{esc(a.doc_title)}}</div>
      </summary>
      <div>${{visibleTags.map(t => `<button class="node-btn ${{selected.type==='tag'&&selected.id===t.tag?'active':''}}" data-type="tag" data-id="${{esc(t.tag)}}">
        <span class="dot dot-${{esc(t.status)}}"></span><span>${{esc(t.tag)}}</span><span class="node-sub">${{esc(t.meaning)}}</span>
      </button>`).join("")}}</div>
    </details>`);
  }}
  const areasHtml = Array.from(areaGroups.entries())
    .sort((a, b) => a[0].localeCompare(b[0], "pt-BR", {{ numeric: true }}))
    .map(([grp, htmls]) => {{
      const gKey = "area:grp:" + grp;
      return `<details class="area-node" data-tkey="${{esc(gKey)}}" ${{detOpen(gKey)}}><summary><div class="area-top"><span>${{esc(grp)}}</span><span class="pill-meta">${{htmls.length}}</span></div></summary><div>${{htmls.join("")}}</div></details>`;
    }}).join("");

  // 2. Lista de Materiais (Memorial) - 5 buckets com subpastas por família
  const matchBom = (x) => matchesQuery([x.codigo, x.family || "", x.descricao || "", x.disciplina || "", ...(x.sampleTags || [])].join(" "), q);
  const visBomMiss = bomMissing.filter(matchBom);
  const visBomInScope = onlyPending ? [] : bomCatalog.filter(x => x.status === "USED_IN_SCOPE" && matchBom(x));
  const visBomOtherScope = onlyPending ? [] : bomCatalog.filter(x => x.status === "USED_OTHER_SCOPE" && matchBom(x));
  const visBomDups = bomDups.filter(matchBom);
  const visBomUnused = onlyPending ? [] : bomCatalog.filter(x => x.status === "UNUSED" && matchBom(x));

  shownNodes += visBomMiss.length + visBomInScope.length + visBomOtherScope.length + visBomDups.length + visBomUnused.length;
  const bomBtn = (key, dotCls, code, subTxt) =>
    `<button class="node-btn ${{selected.type==='bom'&&selected.id===key?'active':''}}" data-type="bom" data-id="${{esc(key)}}"><span class="dot ${{dotCls}}"></span><span>${{valIcon(code)}}${{esc(code)}}</span><span class="node-sub">${{esc(subTxt)}}</span></button>`;

  const renderBomBucketBody = (bucketKey, items, renderItem, forceGroup = false) => {{
    const byFam = new Map();
    items.forEach(x => {{
      const fam = x.family || "Outros";
      if (!byFam.has(fam)) byFam.set(fam, []);
      byFam.get(fam).push(x);
    }});
    if (!forceGroup && (items.length <= 8 || byFam.size < 2)) {{
      return items.map(renderItem).join("");
    }}
    return Array.from(byFam.entries()).sort((a, b) => b[1].length - a[1].length).map(([fam, list]) => {{
      const fKey = `bom:${{bucketKey}}:fam:${{fam}}`;
      return `<details class="area-node" data-tkey="${{esc(fKey)}}" ${{detOpen(fKey)}} style="padding-left:8px"><summary><div class="area-top"><span>${{esc(fam)}}</span><span class="pill-meta">${{list.length}}</span></div></summary><div>${{list.map(renderItem).join("")}}</div></details>`;
    }}).join("");
  }};

  let bomHtml = "";
  if (visBomMiss.length) {{
    bomHtml += `<details class="area-node" data-tkey="bom:miss" ${{detOpen("bom:miss")}}><summary><div class="area-top"><span>🔴 Ausentes no Memorial (LCs)</span><span class="badge b-HIGH">${{visBomMiss.length}}</span></div></summary><div>` +
      renderBomBucketBody("miss", visBomMiss, x => bomBtn("MISSING:" + x.codigo, "dot-HIGH", x.codigo, x.occurrences + "x")) +
      `</div></details>`;
  }}
  if (visBomInScope.length) {{
    const scopeLbl = meta.scope && meta.scope !== "ALL" ? meta.scope : "Instrumentação";
    bomHtml += `<details class="area-node" data-tkey="bom:scope" ${{detOpen("bom:scope")}}><summary><div class="area-top"><span>🟢 Em uso no Escopo (${{esc(scopeLbl)}})</span><span class="badge b-OK">${{visBomInScope.length}}</span></div></summary><div>` +
      renderBomBucketBody("scope", visBomInScope, x => bomBtn("CAT:" + x.codigo, "dot-OK", x.codigo, x.scopeDocCount + " doc")) +
      `</div></details>`;
  }}
  if (visBomOtherScope.length) {{
    bomHtml += `<details class="area-node" data-tkey="bom:other" ${{detOpen("bom:other")}}><summary><div class="area-top"><span>🔵 Em uso em Outras Disciplinas</span><span class="badge b-LIST_ONLY">${{visBomOtherScope.length}}</span></div></summary><div>` +
      renderBomBucketBody("other", visBomOtherScope, x => bomBtn("CAT:" + x.codigo, "dot-LIST_ONLY", x.codigo, x.otherDocCount + " doc")) +
      `</div></details>`;
  }}
  if (visBomDups.length) {{
    bomHtml += `<details class="area-node" data-tkey="bom:dups" ${{detOpen("bom:dups")}}><summary><div class="area-top"><span>🟡 Duplicados no Memorial</span><span class="badge b-MEDIUM">${{visBomDups.length}}</span></div></summary><div>` +
      renderBomBucketBody("dups", visBomDups, x => bomBtn("CAT:" + x.codigo, "dot-MEDIUM", x.codigo, x.duplicateCount + "x")) +
      `</div></details>`;
  }}
  if (visBomUnused.length) {{
    bomHtml += `<details class="area-node" data-tkey="bom:unused" ${{detOpen("bom:unused")}}><summary><div class="area-top"><span>⚪ Sem ocorrência no Projeto</span><span class="badge b-SINGLE_DOC">${{visBomUnused.length}}</span></div></summary><div>` +
      renderBomBucketBody("unused", visBomUnused, x => bomBtn("CAT:" + x.codigo, "dot-SINGLE_DOC", x.codigo, "#" + x.item), true) +
      `</div></details>`;
  }}

  // 3. Documentos Faltantes (agrupados por disciplina)
  const visMissDocs = missingRefs.filter(r => matchesQuery([r.docRef, r.doc_title || "", ...(r.citedIn||[])].join(" "), q));
  shownNodes += visMissDocs.length;
  const missByDisc = new Map();
  visMissDocs.forEach(r => {{
    const grp = docDisciplineLabel(r.docRef);
    if (!missByDisc.has(grp)) missByDisc.set(grp, []);
    missByDisc.get(grp).push(r);
  }});
  const missDocsHtml = Array.from(missByDisc.entries()).sort((a, b) => b[1].length - a[1].length).map(([grp, list]) => {{
    const mKey = "miss:grp:" + grp;
    return `<details class="area-node" data-tkey="${{esc(mKey)}}" ${{detOpen(mKey)}}><summary><div class="area-top"><span>${{esc(grp)}}</span><span class="pill-meta">${{list.length}}</span></div></summary><div>` +
      list.map(r => `<button class="node-btn ${{selected.type==='missing'&&selected.id===r.docRef?'active':''}}" data-type="missing" data-id="${{esc(r.docRef)}}" title="${{esc(r.doc_title || r.docRef)}}"><span class="dot dot-CRITICAL"></span><span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${{esc(r.docRef)}}</span><span class="node-sub">${{r.doc_title ? esc(r.doc_title.slice(0, 22)) : (r.citationCount + " cit.")}}</span></button>`).join("") +
      `</div></details>`;
  }}).join("");

  // 4. Outros TAGs (sem planta) agrupados por tipo / significado
  const otherTags = trace.filter(t => !(t.areas && t.areas.length)).filter(t => {{
    if (onlyPending && t.status === "OK") return false;
    return matchesQuery([t.tag, t.meaning].join(" "), q);
  }});
  shownNodes += otherTags.length;
  const otherByMeaning = new Map();
  otherTags.forEach(t => {{
    const grp = t.meaning || "Outros";
    if (!otherByMeaning.has(grp)) otherByMeaning.set(grp, []);
    otherByMeaning.get(grp).push(t);
  }});
  const otherTagsHtml = Array.from(otherByMeaning.entries()).sort((a, b) => b[1].length - a[1].length).map(([grp, list]) => {{
    const oKey = "other:grp:" + grp;
    return `<details class="area-node" data-tkey="${{esc(oKey)}}" ${{detOpen(oKey)}}><summary><div class="area-top"><span>${{esc(grp)}}</span><span class="pill-meta">${{list.length}}</span></div></summary><div>` +
      list.map(t => `<button class="node-btn ${{selected.type==='tag'&&selected.id===t.tag?'active':''}}" data-type="tag" data-id="${{esc(t.tag)}}"><span class="dot dot-${{esc(t.status)}}"></span><span>${{esc(t.tag)}}</span><span class="node-sub">${{esc(t.status)}}</span></button>`).join("") +
      `</div></details>`;
  }}).join("");

  document.getElementById("treeCount").textContent = `${{shownNodes}} itens`;
  tc.innerHTML = `
    <details class="tree-sec" data-tkey="sec:areas" ${{detOpen("sec:areas")}}><summary><span>Áreas / Plantas</span><span>${{matchedAreas}}</span></summary><div class="tree-list">${{areasHtml || '<div class="muted" style="padding:8px">Nenhuma área encontrada</div>'}}</div></details>
    <details class="tree-sec" data-tkey="sec:bom" ${{detOpen("sec:bom")}}><summary><span>Lista de Materiais (Memorial)</span><span>${{visBomMiss.length + bomCatalog.length}}</span></summary><div class="tree-list">${{bomHtml || '<div class="muted" style="padding:8px">Sem dados de BOM</div>'}}</div></details>
    <details class="tree-sec" data-tkey="sec:miss" ${{detOpen("sec:miss")}}><summary><span>Documentos Faltantes</span><span>${{visMissDocs.length}}</span></summary><div class="tree-list">${{missDocsHtml || '<div class="muted" style="padding:8px">Nenhum doc faltante</div>'}}</div></details>
    <details class="tree-sec" data-tkey="sec:other" ${{detOpen("sec:other")}}><summary><span>Outros TAGs (sem planta)</span><span>${{otherTags.length}}</span></summary><div class="tree-list">${{otherTagsHtml || '<div class="muted" style="padding:8px">Nenhum outro TAG</div>'}}</div></details>
  `;
  tc.scrollTop = prevScroll;
}}

function renderRightPanel(opts) {{
  const rp = document.getElementById("rightPane");
  const crops = opts.crops || [];
  const relAreas = opts.areas || [];
  const relTags = opts.tags || [];
  const relBom = opts.bom || [];
  const relMiss = opts.missing || [];
  let html = "";
  if (crops.length) {{
    html += `<div class="card"><h3>Recortes Visuais (${{crops.length}})</h3><div class="gallery-grid">${{crops.slice(0, 12).map(c => {{
      const pg = c.page || 1;
      const pdfHref = pdfPageUrl(c.rel_path, c.fileUri, pg, c.bbox || "");
      const sheetBtn = c.pageRelPath ? `<button type="button" class="btn-sheet" data-open-sheet="1">Na folha</button>` : "";
      const pdfBtn = pdfHref ? `<a class="btn-link" href="${{esc(pdfHref)}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(pg)}})</a>` : "";
      const nb = Array.isArray(c.normBbox) ? c.normBbox.join(",") : "";
      return `
      <div class="thumb-card" data-crop="${{esc(c.cropRelPath)}}" data-cap="${{esc(c.caption)}}" data-pdf-href="${{esc(pdfHref)}}" data-pdf-page="${{esc(pg)}}" data-page-img="${{esc(c.pageRelPath || "")}}" data-norm-bbox="${{esc(nb)}}" data-bbox="${{esc(c.bbox || "")}}">
        <img src="${{esc(c.cropRelPath)}}" loading="lazy" alt="${{esc(c.caption)}}">
        <div class="thumb-cap"><span>${{esc(c.caption)}}</span><span class="thumb-actions">${{sheetBtn}}${{pdfBtn}}</span></div>
      </div>`;
    }}).join("")}}</div></div>`;
  }}
  if (relAreas.length) {{
    html += `<div class="card"><h3>Áreas / Plantas Relacionadas (${{relAreas.length}})</h3><div>${{relAreas.slice(0, 20).map(a =>
      `<button class="chip" data-type="area" data-id="${{esc(a.rel_path)}}">📂 <strong>${{esc(a.doc_code)}}</strong> <span class="muted">${{esc((a.doc_title || "").slice(0, 26))}}</span></button>`
    ).join("")}}</div></div>`;
  }}
  if (relBom.length) {{
    html += `<div class="card"><h3>Materiais / BOM Relacionados (${{relBom.length}})</h3><div>${{relBom.slice(0, 24).map(b =>
      `<button class="chip" data-type="bom" data-id="${{esc(b.key)}}"><span class="dot ${{b.dot || 'dot-OK'}}"></span><strong>${{esc(b.codigo)}}</strong>${{b.sub ? ` <span class="muted">${{esc(b.sub)}}</span>` : ""}}</button>`
    ).join("")}}</div></div>`;
  }}
  if (relTags.length) {{
    html += `<div class="card"><h3>TAGs Relacionados (${{relTags.length}})</h3><div>${{relTags.slice(0, 30).map(t =>
      `<button class="chip" data-type="tag" data-id="${{esc(t.tag)}}"><span class="dot dot-${{esc(t.status || 'OK')}}"></span><strong>${{esc(t.tag)}}</strong> <span class="muted">${{esc((t.meaning || "").slice(0, 22))}}</span></button>`
    ).join("")}}</div></div>`;
  }}
  if (relMiss.length) {{
    html += `<div class="card"><h3>Docs Faltantes Relacionados (${{relMiss.length}})</h3><div>${{relMiss.slice(0, 16).map(r =>
      `<button class="chip" data-type="missing" data-id="${{esc(r.docRef)}}"><span class="dot dot-CRITICAL"></span>${{esc(r.docRef)}}</button>`
    ).join("")}}</div></div>`;
  }}
  if (!html) {{
    html = `<div class="empty">${{esc(opts.emptyMsg || "Nenhum item relacionado indexado.")}}</div>`;
  }}
  rp.innerHTML = html;
}}

function renderCrops(crops, emptyMsg) {{
  renderRightPanel({{ crops, emptyMsg }});
}}

function getSensorDossier(tag) {{
  const sd = (MODEL.hookupAudit && MODEL.hookupAudit.sensorDossier) || null;
  if (!sd || !tag) return null;
  const norm = String(tag).toUpperCase().replace(/[^A-Z0-9]/g, "");
  return sd[norm] || null;
}}

function findAreaRelByCode(areaCode) {{
  if (!areaCode) return "";
  const mapDigit = {{"510": "8001", "511": "8002", "600": "8003", "610": "8004", "611": "8005", "612": "8006", "613": "8007", "614": "8008"}};
  const zc = mapDigit[String(areaCode)];
  if (!zc) return "";
  const hit = (typeof p2dAreas !== "undefined" ? p2dAreas : []).find(a => String(a.doc_code || "").toUpperCase().includes("ZC " + zc));
  return hit ? hit.rel_path : "";
}}

function renderSensorDossierHtml(tag) {{
  const d = getSensorDossier(tag);
  if (!d || !Array.isArray(d.typicals) || !d.typicals.length) return "";
  const o2Badge = d.o2Clean
    ? '<span class="badge b-FALTANDO">LIMPEZA O2 (LS 034-60X)</span>'
    : '<span class="badge b-LINDE">SEM LIMPEZA O2</span>';
  const metaParts = [];
  if (d.locacao) metaParts.push(`<strong>Locação / Linha:</strong> <code>${{esc(d.locacao)}}</code>`);
  if (d.areaLabel) {{
    const aRel = findAreaRelByCode(d.areaCode);
    metaParts.push(aRel
      ? `<strong>Área:</strong> <button type="button" class="btn-link" data-open-plan2d="${{esc(aRel)}}" data-p2d-goto-area="${{esc(aRel)}}" data-p2d-page="1" data-p2d-goto-page="1" data-p2d-tag="${{esc(tag)}}" data-p2d-goto-tag="${{esc(tag)}}" data-p2d-goto-kind="inst">🗺️ ${{esc(d.areaLabel)}}</button>`
      : `<strong>Área:</strong> <span class="pill-meta">${{esc(d.areaLabel)}}</span>`);
  }}
  if (d.pid) metaParts.push(`<strong>P&amp;ID:</strong> <code>${{esc(d.pid)}}</code> <span class="muted" style="font-size:11px">(PDF não fornecido)</span>`);
  const typsHtml = d.typicals.map(tp => {{
    const kindClr = tp.kind === "Elétrico" ? "#0369a1" : (tp.kind === "Pneumático" ? "#7c3aed" : "#b45309");
    const bomRows = (tp.bom || []).map(b => {{
      const jmpBtn = b.hookupItem
        ? `<button type="button" class="btn-link" style="font-size:10.5px;padding:2px 6px;white-space:nowrap" data-p2d-jump="hookup" data-p2d-id="${{b.hookupItem}}">${{esc(b.code)}}</button>`
        : (b.memCode ? `<button type="button" class="btn-link" style="font-size:10.5px;padding:2px 6px;white-space:nowrap" data-p2d-jump="bom7002" data-p2d-id="${{esc(b.memCode)}}">${{esc(b.memCode)}}</button>` : `<code style="font-size:10.5px;white-space:nowrap">${{esc(b.code)}}</code>`);
      return `<tr>
        <td style="width:1%;white-space:nowrap;overflow:visible">${{jmpBtn}}</td>
        <td style="white-space:normal;overflow:visible;word-break:break-word">${{esc(b.desc)}}${{b.dim ? ` <span class="muted">(${{esc(b.dim)}})</span>` : ""}}</td>
        <td class="num" style="width:1%;white-space:nowrap;overflow:visible"><strong>${{esc(b.parcial || "—")}}</strong></td>
        <td class="num muted" style="width:1%;white-space:nowrap;overflow:visible">${{esc(b.geral || "—")}}</td>
      </tr>`;
    }}).join("");
    return `<div style="margin-top:8px;padding:8px;border:1px solid #cbd5e1;border-radius:6px;background:#ffffff">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px">
        <div>
          <span class="pill-meta" style="background:${{kindClr}};color:#fff;border-color:${{kindClr}}">${{esc(tp.kind)}}</span>
          <strong>${{esc(tp.shortDoc)}} · p.${{tp.page}}</strong>
          <span class="muted" style="font-size:11px">· ${{esc(tp.title)}}</span>
        </div>
        <button type="button" class="btn-link" data-open-plan2d="${{esc(tp.relPath)}}" data-p2d-goto-area="${{esc(tp.relPath)}}" data-p2d-page="${{tp.page}}" data-p2d-goto-page="${{tp.page}}" data-p2d-tag="${{esc(tag)}}" data-p2d-goto-tag="${{esc(tag)}}" data-p2d-goto-kind="inst">🗺️ Abrir Típico 2D (p.${{tp.page}})</button>
      </div>
      ${{bomRows ? `<div style="overflow-x:auto"><table class="q-subtable" style="width:100%;table-layout:auto;font-size:11px">
        <thead><tr><th style="width:1%;white-space:nowrap">Código</th><th>Material / Dimensão</th><th class="num" style="width:1%;white-space:nowrap">Qtd/Sens.</th><th class="num" style="width:1%;white-space:nowrap">Total</th></tr></thead>
        <tbody>${{bomRows}}</tbody>
      </table></div>` : '<div class="muted">Sem tabela de materiais nesta folha.</div>'}}
    </div>`;
  }}).join("");
  return `<div class="card" style="background:#f8fafc;border-color:#93c5fd">
    <h3 style="color:#1e3a8a;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <span>Dossiê de Montagem &amp; Típicos (${{d.typicals.length}})</span>
      ${{o2Badge}}
    </h3>
    ${{metaParts.length ? `<div style="font-size:12px;margin-bottom:6px">${{metaParts.join(" &nbsp;·&nbsp; ")}}</div>` : ""}}
    ${{typsHtml}}
  </div>`;
}}

function renderCenter() {{
  renderBreadcrumb();
  const cp = document.getElementById("centerPane");
  const ct = document.getElementById("centerTitle");

  if (selected.type === "tag") {{
    const t = traceByTag.get(selected.id);
    if (!t) return;
    ct.textContent = `TAG Inspector · ${{t.tag}}`;
    const aliasesHtml = (t.aliases && t.aliases.length > 1) ? `<div class="muted">Grafias encontradas: ${{t.aliases.map(a => `<code>${{esc(a)}}</code>`).join(" ")}}</div>` : "";
    const overlapBadge = (t.overlapLayouts && t.overlapLayouts.length > 1)
      ? `<span class="badge b-MEDIUM">Sobreposição: ${{t.overlapLayouts.length}} plantas (contado 1×)</span>` : "";
    const overlapNote = (t.overlapLayouts && t.overlapLayouts.length > 1)
      ? `<div class="muted" style="margin-top:4px">Presente em múltiplas plantas: ${{t.overlapLayouts.map(x => `<code>${{esc(x)}}</code>`).join(" ")}}</div>` : "";
    const flowCard = (lbl, items) => `<div class="flow-box"><div class="fl-lbl">${{lbl}}</div><div>${{items && items.length ? items.map(x => `<code>${{esc(x)}}</code>`).join("<br>") : '<span class="muted">—</span>'}}</div></div>`;
    const evs = t.evidences || [];
    const tagPlanLoc = findTagInPlan2d(t.tag);
    const plan2dBtn = tagPlanLoc ? `<button type="button" class="crumb-back" data-open-plan2d="${{esc(tagPlanLoc.areaRel)}}" data-p2d-page="${{esc(tagPlanLoc.page)}}" data-p2d-tag="${{esc(t.tag)}}">🗺️ Ver na Planta 2D</button>` : "";
    cp.innerHTML = `
      <div class="card">
        <h2><span>${{esc(t.tag)}}</span><span class="badge b-${{esc(t.status)}}">${{esc(t.status)}}</span>${{overlapBadge}}${{plan2dBtn}}</h2>
        <div><strong>${{esc(t.meaning)}}</strong> · ${{t.docCount}} documento(s) único(s)</div>
        ${{aliasesHtml}}
        ${{overlapNote}}
        <div class="flow">
          ${{flowCard("Planta / Área", t.areas)}}
          ${{flowCard("Lista de Cabos", t.cableLists)}}
          ${{flowCard("Típicos", t.typicals)}}
          ${{flowCard("Outros Docs", t.otherDocs)}}
        </div>
      </div>
      ${{renderSensorDossierHtml(t.tag)}}
      <div class="card">
        <h3>Evidências Extraídas (${{evs.length}})</h3>
        ${{evs.length ? evs.map(ev => `
          <div class="ev-item">
            <div class="ev-head">
              <div><strong>${{esc(ev.doc_code || ev.rel_path)}}</strong> · <span class="muted">${{esc(ev.doc_title || "")}} (${{esc(ev.role)}} · ${{esc(ev.location)}})</span></div>
              ${{openBtn(ev.rel_path, ev.fileUri, resolveAbsPath(ev), "Abrir original", "btn-link", ev.page || null, getExt(ev.rel_path || ev.fileUri) === ".pdf")}}
            </div>
            <div class="ev-snip">${{esc(ev.snippet || "(sem trecho de texto)")}}</div>
          </div>`).join("") : '<div class="muted">Sem trechos indexados.</div>'}}
      </div>`;
    const crops = evs.filter(e => e.cropRelPath).map(e => ({{
      cropRelPath: e.cropRelPath,
      pageRelPath: e.pageRelPath || "",
      normBbox: e.normBbox || null,
      bbox: e.bbox || "",
      caption: `${{e.doc_code || e.rel_path}} · p.${{e.page || 1}} · ${{e.location}}`,
      rel_path: e.rel_path || "",
      fileUri: e.fileUri || "",
      page: e.page || 1,
    }}));
    const tagAreas = areas.filter(a => (t.areas || []).includes(a.doc_code));
    const loopNum = (t.tag.match(/\\d{3,5}/) || [""])[0];
    const siblingTags = loopNum ? trace.filter(x => x.tag !== t.tag && x.tag.includes(loopNum)) : [];
    const tagDocSet = new Set([...(t.areas || []), ...(t.cableLists || []), ...(t.typicals || [])]);
    const relBom = quantifiedBom.filter(q => (q.totalQty > 0) && (q.sources || []).some(s => tagDocSet.has(s.doc_code))).slice(0, 15).map(q => ({{
      key: (q.inMemorial ? "CAT:" : "MISSING:") + q.codigo,
      codigo: q.codigo,
      dot: q.inMemorial ? "dot-OK" : "dot-HIGH",
      sub: `${{q.totalQty}} ${{q.unit}}`,
    }}));
    renderRightPanel({{ crops, areas: tagAreas, tags: siblingTags, bom: relBom }});
  }} else if (selected.type === "area") {{
    const a = areaByRel.get(selected.id);
    if (!a) return;
    ct.textContent = `Área / Planta · ${{a.doc_code}}`;
    const citedMissing = missingRefs.filter(r => (r.citedIn || []).includes(a.rel_path));
    const areaPlanBtn = (a.interactivePages && a.interactivePages.length) ? `<button type="button" class="crumb-back" data-open-plan2d="${{esc(a.rel_path)}}" data-p2d-page="${{esc(a.interactivePages[0].page)}}" data-p2d-tag="">🗺️ Ver na Planta 2D</button>` : "";
    cp.innerHTML = `
      <div class="card">
        <h2><span>${{esc(a.doc_code)}}</span>${{areaPlanBtn}}${{openBtn(a.rel_path, a.fileUri, resolveAbsPath(a), "Abrir planta", "btn-link", 1, getExt(a.rel_path || a.fileUri) === ".pdf")}}</h2>
        <div><strong>${{esc(a.doc_title)}}</strong></div>
        <div class="muted">${{esc(a.rel_path)}} · ${{a.tagCount}} TAGs (${{a.okCount}} OK, ${{a.orphanCount}} órfãos)</div>
      </div>
      ${{citedMissing.length ? `<div class="card"><h3>Documentos Faltantes Citados nesta Planta</h3>${{citedMissing.map(r => `<button class="chip" data-type="missing" data-id="${{esc(r.docRef)}}"><span class="dot dot-CRITICAL"></span>${{esc(r.docRef)}}</button>`).join("")}}</div>` : ""}}
      <div class="card">
        <h3>TAGs nesta Área (${{a.tags.length}})</h3>
        <div>${{a.tags.map(t => `<button class="chip" data-type="tag" data-id="${{esc(t.tag)}}"><span class="dot dot-${{esc(t.status)}}"></span><strong>${{esc(t.tag)}}</strong> <span class="muted">${{esc(t.meaning)}}</span></button>`).join("")}}</div>
      </div>`;
    const seenCrop = new Set();
    const areaCrops = [];
    for (const t of (a.tags || [])) {{
      const fullT = traceByTag.get(t.tag);
      for (const e of ((fullT && fullT.evidences) || [])) {{
        if (e.cropRelPath && (e.rel_path === a.rel_path || e.doc_code === a.doc_code) && !seenCrop.has(e.cropRelPath)) {{
          seenCrop.add(e.cropRelPath);
          areaCrops.push({{
            cropRelPath: e.cropRelPath,
            pageRelPath: e.pageRelPath || "",
            normBbox: e.normBbox || null,
            bbox: e.bbox || "",
            caption: `${{t.tag}} · p.${{e.page || 1}} · ${{e.location}}`,
            rel_path: e.rel_path || a.rel_path || "",
            fileUri: e.fileUri || a.fileUri || "",
            page: e.page || 1,
          }});
        }}
      }}
    }}
    const areaBom = quantifiedBom.filter(q => (q.sources || []).some(s => s.doc_code === a.doc_code) || (q.crops || []).some(c => c.doc_code === a.doc_code)).map(q => ({{
      key: (q.inMemorial ? "CAT:" : "MISSING:") + q.codigo,
      codigo: q.codigo,
      dot: q.inMemorial ? "dot-OK" : "dot-HIGH",
      sub: q.totalQty > 0 ? `${{q.totalQty}} ${{q.unit}}` : "",
    }}));
    renderRightPanel({{ crops: areaCrops, bom: areaBom, missing: citedMissing, emptyMsg: "Sem recortes PNG nesta área." }});
  }} else if (selected.type === "bom") {{
    const item = bomByKey.get(selected.id);
    if (!item) return;
    ct.textContent = `Memorial BOM · ${{item.codigo}}`;
    const curVal = valMap[item.codigo] || {{status: "", note: ""}};
    const badgeCls = item.status === "USED_IN_SCOPE" ? "OK" : (item.status === "USED_OTHER_SCOPE" ? "LIST_ONLY" : (item.status === "MISSING_FROM_MEMORIAL" ? "HIGH" : "SINGLE_DOC"));
    const dupWarn = item.duplicateCount > 1 ? `<div style="margin-top:8px;padding:8px 10px;border-radius:6px;background:#fef3c7;border:1px solid #f59e0b;color:#92400e;"><strong>Atenção:</strong> Código duplicado ${{item.duplicateCount}}× dentro do Memorial!</div>` : "";
    const renderDocList = (docs) => docs && docs.length ? docs.map(d => {{
      const lk = docLinks[d];
      return `<div class="ev-item"><div class="ev-head"><div><strong>${{esc(d)}}</strong> ${{lk ? `<span class="muted">· ${{esc(lk.doc_title || lk.rel_path)}}</span>` : ""}}</div>${{lk ? openBtn(lk.rel_path, lk.fileUri, resolveAbsPath(lk), "Abrir original", "btn-link", null, getExt(lk.rel_path || lk.fileUri) === ".pdf") : ""}}</div></div>`;
    }}).join("") : '<div class="muted">Nenhum documento encontrado.</div>';

    const lcLinks = item.fileLinks || [];
    const tags = item.sampleTags || [];
    cp.innerHTML = `
      <div class="card">
        <h2><code>${{esc(item.codigo)}}</code><span class="badge b-${{badgeCls}}">${{esc(item.status)}}</span></h2>
        ${{item.kind === "catalog" ? `
          <div><strong>Item #${{esc(item.item)}}</strong> · ${{esc(item.disciplina || "—")}} · Família: <strong>${{esc(item.family)}}</strong></div>
          <div style="margin-top:8px;padding:8px 10px;background:#f8fafc;border:1px solid var(--soft);border-radius:6px;">${{esc(item.descricao || "(sem descrição)")}}</div>
          ${{dupWarn}}
        ` : `
          <div><strong>Sem cadastro no Memorial de Materiais</strong></div>
          <div class="muted" style="margin-top:4px">Ocorrências em Listas de Cabos: ${{esc(item.occurrences)}}</div>
        `}}
        <div class="val-bar" data-val-code="${{esc(item.codigo)}}">
          <strong>Checklist de Validação (salvo no navegador)</strong>
          <div class="val-btns">
            <button class="val-btn ${{curVal.status==='VALIDADO'?'sel-VALIDADO':''}}" data-val-set="VALIDADO">✅ Validado</button>
            <button class="val-btn ${{curVal.status==='REVISAR'?'sel-REVISAR':''}}" data-val-set="REVISAR">⚠️ Revisar</button>
            <button class="val-btn ${{curVal.status==='REJEITAR'?'sel-REJEITAR':''}}" data-val-set="REJEITAR">❌ Rejeitar</button>
            <button class="val-btn" data-val-set="">Limpar</button>
          </div>
          <input type="text" class="val-note" id="valNoteInput" placeholder="Observação / justificativa de engenharia..." value="${{esc(curVal.note || "")}}">
        </div>
      </div>
      ${{item.kind === "catalog" ? `
        <div class="card"><h3>Documentos no Escopo (${{item.scopeDocCount || 0}})</h3>${{renderDocList(item.scopeDocs)}}</div>
        <div class="card"><h3>Documentos em Outros Escopos (${{item.otherDocCount || 0}})</h3>${{renderDocList(item.otherDocs)}}</div>
      ` : `
        <div class="card"><h3>Planilhas onde aparece (${{lcLinks.length}})</h3>
          ${{lcLinks.length ? lcLinks.map(l => `<div class="ev-item"><div class="ev-head"><span><strong>${{esc(l.doc_code || l.doc_title)}}</strong> · <span class="muted">${{esc(l.rel_path)}}</span></span>${{openBtn(l.rel_path, l.fileUri, resolveAbsPath(l), "Abrir original")}}</div></div>`).join("") : '<div class="muted">—</div>'}}
        </div>
        <div class="card"><h3>TAGs de Exemplo</h3><div>${{tags.length ? tags.map(tg => `<button class="chip" data-type="tag" data-id="${{esc(tg)}}">${{esc(tg)}}</button>`).join("") : '<span class="muted">—</span>'}}</div></div>
      `}}`;
    const qRow = quantifiedBom.find(q => q.codigo === item.codigo);
    const bomCrops = ((qRow && qRow.crops) || []).map(c => ({{
      cropRelPath: c.cropRelPath,
      pageRelPath: c.pageRelPath || "",
      normBbox: c.normBbox || null,
      bbox: c.bbox || "",
      caption: `${{item.codigo}} · ${{c.doc_code || ""}} · ${{c.location || ""}}`,
      rel_path: c.rel_path || "",
      fileUri: c.fileUri || "",
      page: c.page || 1,
    }}));
    const bomDocCodes = new Set([...(item.scopeDocs || []), ...(item.otherDocs || []), ...((qRow && qRow.sources) || []).map(s => s.doc_code)]);
    const bomAreas = areas.filter(a => bomDocCodes.has(a.doc_code));
    const bomTags = (item.sampleTags || []).map(tg => traceByTag.get(tg) || {{ tag: tg, status: "OK", meaning: "" }});
    renderRightPanel({{ crops: bomCrops, areas: bomAreas, tags: bomTags, emptyMsg: "Sem recortes visuais ou áreas vinculadas para este código." }});
  }} else if (selected.type === "missing") {{
    const ref = missingRefByCode.get(selected.id);
    if (!ref) return;
    ct.textContent = `Documento Faltante · ${{ref.docRef}}`;
    const byCode = new Map();
    (ref.citedInLinks || []).forEach(l => {{
      const k = l.doc_code || l.rel_path;
      if (!byCode.has(k)) byCode.set(k, {{ doc_code: l.doc_code || l.doc_title, rel_path: l.rel_path, files: [] }});
      byCode.get(k).files.push(l);
    }});
    cp.innerHTML = `
      <div class="card">
        <h2><code>${{esc(ref.docRef)}}</code><span class="badge b-CRITICAL">FALTANTE</span></h2>
        ${{ref.doc_title ? `<div style="margin:4px 0 6px"><strong>${{esc(ref.doc_title)}}</strong></div>` : ""}}
        <div class="muted">Citado em ${{byCode.size}} documento(s) único(s) (${{(ref.citedInLinks || []).length}} arquivo(s)), porém nenhum arquivo com este código foi encontrado no índice.</div>
      </div>
      <div class="card">
        <h3>Onde é citado (${{byCode.size}} documento(s))</h3>
        ${{Array.from(byCode.values()).map(g => `<div class="ev-item"><div class="ev-head">
          <div><strong>${{esc(g.doc_code)}}</strong><div class="muted">${{esc(g.rel_path)}}</div></div>
          <div style="display:flex;gap:5px;flex-wrap:wrap">${{g.files.map(f => {{
            const ext = (f.rel_path.split(".").pop() || "").toUpperCase();
            return openBtn(f.rel_path, f.fileUri, resolveAbsPath(f), "Abrir " + ext, "btn-link", null, ext === "PDF");
          }}).join("")}}</div>
        </div></div>`).join("")}}
      </div>`;
    const citedCodes = new Set(Array.from(byCode.keys()));
    const relAreas = areas.filter(a => citedCodes.has(a.doc_code) || (ref.citedIn || []).includes(a.rel_path));
    const relTagsMap = new Map();
    relAreas.forEach(a => (a.tags || []).forEach(t => {{ if (!relTagsMap.has(t.tag)) relTagsMap.set(t.tag, t); }}));
    const relCrops = [];
    const seenC = new Set();
    relAreas.forEach(a => (a.tags || []).slice(0, 8).forEach(t => {{
      const ft = traceByTag.get(t.tag);
      ((ft && ft.evidences) || []).forEach(e => {{
        if (e.cropRelPath && (e.doc_code === a.doc_code) && !seenC.has(e.cropRelPath) && relCrops.length < 6) {{
          seenC.add(e.cropRelPath);
          relCrops.push({{
            cropRelPath: e.cropRelPath,
            pageRelPath: e.pageRelPath || "",
            normBbox: e.normBbox || null,
            bbox: e.bbox || "",
            caption: `${{a.doc_code}} · ${{t.tag}}`,
            rel_path: e.rel_path || a.rel_path || "",
            fileUri: e.fileUri || a.fileUri || "",
            page: e.page || 1,
          }});
        }}
      }});
    }}));
    renderRightPanel({{ crops: relCrops, areas: relAreas, tags: Array.from(relTagsMap.values()), emptyMsg: "Nenhum item relacionado indexado." }});
  }} else {{
    ct.textContent = "Visão Geral da Auditoria";
    cp.innerHTML = `
      <div class="card">
        <h2>${{esc(meta.projectName || "Projeto")}}</h2>
        <div class="muted">Perfil: <strong>${{esc(meta.profileUsed)}}</strong> · Escopo: <strong>${{esc(meta.scope)}}</strong> · Gerado: ${{esc(meta.generatedAt)}}</div>
        <div style="margin-top:8px">${{(meta.memorialRelPath || meta.memorialUri) ? openBtn(meta.memorialRelPath || "", meta.memorialUri || "", meta.memorialPath || "", "Abrir Memorial / Catálogo") : '<span class="muted">Nenhum Memorial detectado</span>'}}</div>
      </div>
      <div class="card">
        <h3>Principais Achados (${{findings.length}})</h3>
        ${{findings.slice(0, 20).map(f => `<div class="ev-item">
          <div class="ev-head"><div><span class="badge b-${{esc(f.severity)}}">${{esc(f.severity)}}</span> <strong>${{esc(f.title)}}</strong></div><code>${{esc(f.code)}}</code></div>
          <div class="muted">${{esc(f.detail)}}</div>
        </div>`).join("") || '<div class="muted">Nenhum achado registrado.</div>'}}
      </div>`;
    renderCrops([], "Selecione uma Área ou TAG na árvore à esquerda para inspecionar evidências e recortes PNG.");
  }}
}}

function selectNode(type, id, skipHistory) {{
  if (!skipHistory && (selected.type !== type || selected.id !== id)) {{
    navHistory.push({{ type: selected.type, id: selected.id }});
    if (navHistory.length > 40) navHistory.shift();
  }}
  if (type === "area") lastAreaId = id;
  selected = {{ type, id }};
  syncTreeActive();
  renderCenter();
}}

document.getElementById("treeContainer").addEventListener("toggle", (e) => {{
  const det = e.target;
  if (det && det.tagName === "DETAILS" && det.dataset.tkey) {{
    if (det.open) openTreeKeys.add(det.dataset.tkey);
    else openTreeKeys.delete(det.dataset.tkey);
  }}
}}, true);

document.getElementById("collapseTreeBtn").addEventListener("click", () => {{
  openTreeKeys.clear();
  document.querySelectorAll("#treeContainer details[open]").forEach(d => {{ d.open = false; }});
}});

document.getElementById("centerBreadcrumb").addEventListener("click", (e) => {{
  const back = e.target.closest("#crumbBackBtn");
  if (back && navHistory.length) {{
    const prev = navHistory.pop();
    selectNode(prev.type, prev.id, true);
    return;
  }}
  const modeBtn = e.target.closest("[data-crumb-mode]");
  if (modeBtn) {{
    const targetBtn = document.querySelector(`.mode-btn[data-mode="${{modeBtn.dataset.crumbMode}}"]`);
    if (targetBtn) targetBtn.click();
    return;
  }}
  const btn = e.target.closest("[data-crumb-type][data-crumb-id]");
  if (btn) {{ selectNode(btn.dataset.crumbType, btn.dataset.crumbId); }}
}});

document.getElementById("treeContainer").addEventListener("click", (e) => {{
  const btn = e.target.closest("[data-type][data-id]");
  if (btn) {{ selectNode(btn.dataset.type, btn.dataset.id); return; }}
  const areaSum = e.target.closest("[data-select-area]");
  if (areaSum) {{ selectNode("area", areaSum.dataset.selectArea); }}
}});
document.getElementById("centerPane").addEventListener("click", (e) => {{
  const p2dJump = e.target.closest("[data-open-plan2d]");
  if (p2dJump) {{
    openInPlan2d(p2dJump.dataset.openPlan2d, Number(p2dJump.dataset.p2dPage || 1), p2dJump.dataset.p2dTag || "");
    return;
  }}
  const modeJmp = e.target.closest("[data-p2d-jump]");
  if (modeJmp) {{
    const tp = modeJmp.dataset.p2dJump;
    const gid = modeJmp.dataset.p2dId;
    if (tp === "hookup") {{
      hkSelectedItem = Number(gid);
      const b = document.querySelector('.mode-btn[data-mode="hookup"]');
      if (b) b.click();
      renderHookupTable();
      renderHookupDetail(hkSelectedItem);
    }} else if (tp === "bom7002") {{
      qSelectedCode = gid;
      qFilter = "all";
      const qs = document.getElementById("qSearch");
      if (qs) qs.value = "";
      document.querySelectorAll(".q-pill[data-qfilter]").forEach(x => x.classList.toggle("active", x.dataset.qfilter === "all"));
      const b = document.querySelector('.mode-btn[data-mode="bom7002"]');
      if (b) b.click();
      renderQuantTable();
      renderQuantDetail(gid);
      const selRow = document.querySelector('#qTableWrap tr.selected');
      if (selRow) selRow.scrollIntoView({{ block: "center" }});
    }}
    return;
  }}
  const chip = e.target.closest("[data-type][data-id]");
  if (chip) {{ selectNode(chip.dataset.type, chip.dataset.id); return; }}
  const vbtn = e.target.closest("[data-val-set]");
  if (vbtn) {{
    const bar = vbtn.closest("[data-val-code]");
    const code = bar.dataset.valCode;
    const st = vbtn.dataset.valSet;
    const noteEl = document.getElementById("valNoteInput");
    const note = noteEl ? noteEl.value : "";
    if (!st && !note) delete valMap[code];
    else valMap[code] = {{status: st, note: note}};
    saveValMap();
    renderTree();
    renderCenter();
  }}
}});
document.getElementById("centerPane").addEventListener("input", (e) => {{
  if (e.target && e.target.id === "valNoteInput") {{
    const bar = e.target.closest("[data-val-code]");
    const code = bar.dataset.valCode;
    const prev = valMap[code] || {{status: "", note: ""}};
    valMap[code] = {{status: prev.status, note: e.target.value}};
    saveValMap();
  }}
}});
// ---- Pure-JS Styled OOXML (.xlsx) Builder (Zero dependencies, 100% offline) ----
const _XLSX_CRC_TABLE = (() => {{
  const t = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {{
    let c = i;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
    t[i] = c >>> 0;
  }}
  return t;
}})();

function _xlsxCrc32(bytes) {{
  let c = 0xFFFFFFFF;
  for (let i = 0; i < bytes.length; i++) c = _XLSX_CRC_TABLE[(c ^ bytes[i]) & 0xFF] ^ (c >>> 8);
  return (c ^ 0xFFFFFFFF) >>> 0;
}}

function _xlsxColLetter(idx) {{
  let s = "", n = idx + 1;
  while (n > 0) {{
    const rem = (n - 1) % 26;
    s = String.fromCharCode(65 + rem) + s;
    n = Math.floor((n - 1) / 26);
  }}
  return s;
}}

function _xlsxXmlEsc(val) {{
  return String(val ?? "")
    .replace(/[\\x00-\\x08\\x0B\\x0C\\x0E-\\x1F]/g, "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}}

function _xlsxStatusStyle(val) {{
  const v = String(val ?? "").trim().toUpperCase();
  if (v === "QUANTIFICADO" || v === "USED_IN_SCOPE" || v === "VALIDADO" || v === "SIM") return 7;
  if (v === "QUANTIFICADO_SEM_MEMORIAL" || v === "REVISAR") return 8;
  if (v === "MISSING_FROM_MEMORIAL" || v === "REJEITAR" || v === "NAO") return 9;
  if (v === "USO_SEM_QTD" || v === "USED_OTHER_SCOPE") return 10;
  if (v === "SEM_OCORRENCIA" || v === "UNUSED") return 11;
  return 2;
}}

function _xlsxBuildZip(entries) {{
  const enc = new TextEncoder();
  const parts = [];
  const central = [];
  let offset = 0;
  for (const [name, content] of entries) {{
    const nameBytes = enc.encode(name);
    const dataBytes = typeof content === "string" ? enc.encode(content) : content;
    const crc = _xlsxCrc32(dataBytes);
    const lh = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(lh.buffer);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, 0x0800, true);
    lv.setUint16(8, 0, true);
    lv.setUint16(10, 0, true);
    lv.setUint16(12, 0x5421, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, dataBytes.length, true);
    lv.setUint32(22, dataBytes.length, true);
    lv.setUint16(26, nameBytes.length, true);
    lv.setUint16(28, 0, true);
    lh.set(nameBytes, 30);
    parts.push(lh, dataBytes);

    const cd = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(cd.buffer);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, 0x0800, true);
    cv.setUint16(10, 0, true);
    cv.setUint16(12, 0, true);
    cv.setUint16(14, 0x5421, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, dataBytes.length, true);
    cv.setUint32(24, dataBytes.length, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint16(30, 0, true);
    cv.setUint16(32, 0, true);
    cv.setUint16(34, 0, true);
    cv.setUint16(36, 0, true);
    cv.setUint32(38, 0, true);
    cv.setUint32(42, offset, true);
    cd.set(nameBytes, 46);
    central.push(cd);

    offset += lh.length + dataBytes.length;
  }}
  const cdOffset = offset;
  let cdSize = 0;
  for (const c of central) {{ parts.push(c); cdSize += c.length; }}
  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, cdSize, true);
  ev.setUint32(16, cdOffset, true);
  ev.setUint16(20, 0, true);
  parts.push(eocd);
  return new Blob(parts, {{ type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }});
}}

function buildStyledXlsx(sheetName, columns, rows) {{
  const safeSheet = _xlsxXmlEsc(String(sheetName || "Dados").replace(/[\\\\/*?:\\[\\]]/g, " ").trim().slice(0, 31) || "Dados");
  const colCount = columns.length;
  const lastCol = _xlsxColLetter(colCount - 1);
  const hasTable = rows.length > 0;
  const lastRow = rows.length + 1;
  const refRange = `A1:${{lastCol}}${{lastRow}}`;

  const colsXml = `<cols>${{columns.map((c, idx) => `<col min="${{idx + 1}}" max="${{idx + 1}}" width="${{c.width || 16}}" customWidth="1"/>`).join("")}}</cols>`;

  const hdrCells = columns.map((c, ci) => {{
    const ref = `${{_xlsxColLetter(ci)}}1`;
    return `<c r="${{ref}}" t="inlineStr" s="1"><is><t>${{_xlsxXmlEsc(c.name)}}</t></is></c>`;
  }}).join("");
  const rowXmls = [`<row r="1" ht="24" customHeight="1">${{hdrCells}}</row>`];

  for (let ri = 0; ri < rows.length; ri++) {{
    const rnum = ri + 2;
    const rvals = rows[ri];
    const cells = columns.map((c, ci) => {{
      const ref = `${{_xlsxColLetter(ci)}}${{rnum}}`;
      const raw = rvals[ci];
      const kind = c.kind || "text";
      if (raw === null || raw === undefined || raw === "") {{
        const emptyS = kind === "wrap" ? 3 : 2;
        return `<c r="${{ref}}" s="${{emptyS}}"/>`;
      }}
      if ((kind === "int" || kind === "dec") && typeof raw === "number" && Number.isFinite(raw)) {{
        const sIdx = kind === "int" ? 5 : 6;
        return `<c r="${{ref}}" t="n" s="${{sIdx}}"><v>${{raw}}</v></c>`;
      }}
      const sVal = String(raw);
      let sIdx = 2;
      if (kind === "wrap") sIdx = 3;
      else if (kind === "code") sIdx = 4;
      else if (kind === "status") sIdx = _xlsxStatusStyle(sVal);
      const escTxt = _xlsxXmlEsc(sVal);
      const spAttr = (sVal.startsWith(" ") || sVal.endsWith(" ")) ? ' xml:space="preserve"' : "";
      return `<c r="${{ref}}" t="inlineStr" s="${{sIdx}}"><is><t${{spAttr}}>${{escTxt}}</t></is></c>`;
    }}).join("");
    rowXmls.push(`<row r="${{rnum}}">${{cells}}</row>`);
  }}

  const stylesXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="1"><numFmt numFmtId="164" formatCode="#,##0.###"/></numFmts>
  <fonts count="9">
    <font><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF0F172A"/><name val="Consolas"/></font>
    <font><b/><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF166534"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF92400E"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF991B1B"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF1E40AF"/><name val="Calibri"/></font>
    <font><sz val="10"/><color rgb="FF475569"/><name val="Calibri"/></font>
  </fonts>
  <fills count="8">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF0F172A"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDCFCE7"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEE2E2"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDBEAFE"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF1F5F9"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border><left style="thin"><color rgb="FFCBD5E1"/></left><right style="thin"><color rgb="FFCBD5E1"/></right><top style="thin"><color rgb="FFCBD5E1"/></top><bottom style="thin"><color rgb="FFCBD5E1"/></bottom><diagonal/></border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="12">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"><alignment vertical="top"/></xf>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>
    <xf numFmtId="3" fontId="3" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="top"/></xf>
    <xf numFmtId="164" fontId="3" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="top"/></xf>
    <xf numFmtId="0" fontId="4" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="top"/></xf>
    <xf numFmtId="0" fontId="5" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="top"/></xf>
    <xf numFmtId="0" fontId="6" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="top"/></xf>
    <xf numFmtId="0" fontId="7" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="top"/></xf>
    <xf numFmtId="0" fontId="8" fillId="7" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="top"/></xf>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>`;

  const sheetXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <dimension ref="${{refRange}}"/>
  <sheetViews><sheetView tabSelected="1" workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <sheetFormatPr defaultRowHeight="18"/>
  ${{colsXml}}
  <sheetData>${{rowXmls.join("")}}</sheetData>
  ${{hasTable ? '<tableParts count="1"><tablePart r:id="rId1"/></tableParts>' : ""}}
</worksheet>`;

  const tableXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<table xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" id="1" name="TabelaExport" displayName="TabelaExport" ref="${{refRange}}" totalsRowShown="0">
  <autoFilter ref="${{refRange}}"/>
  <tableColumns count="${{colCount}}">${{columns.map((c, idx) => `<tableColumn id="${{idx + 1}}" name="${{_xlsxXmlEsc(c.name)}}"/>`).join("")}}</tableColumns>
  <tableStyleInfo name="TableStyleMedium2" showFirstColumn="0" showLastColumn="0" showRowStripes="1" showColumnStripes="0"/>
</table>`;

  const ctTable = hasTable ? '<Override PartName="/xl/tables/table1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml"/>' : "";
  const contentTypesXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  ${{ctTable}}
</Types>`;

  const relsXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>`;

  const workbookXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets><sheet name="${{safeSheet}}" sheetId="1" r:id="rId1"/></sheets>
</workbook>`;

  const wbRelsXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>`;

  const entries = [
    ["[Content_Types].xml", contentTypesXml],
    ["_rels/.rels", relsXml],
    ["xl/workbook.xml", workbookXml],
    ["xl/_rels/workbook.xml.rels", wbRelsXml],
    ["xl/styles.xml", stylesXml],
    ["xl/worksheets/sheet1.xml", sheetXml],
  ];
  if (hasTable) {{
    const sheetRelsXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/table" Target="../tables/table1.xml"/>
</Relationships>`;
    entries.push(["xl/worksheets/_rels/sheet1.xml.rels", sheetRelsXml]);
    entries.push(["xl/tables/table1.xml", tableXml]);
  }}
  return _xlsxBuildZip(entries);
}}

function downloadBlob(blob, filename) {{
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}}

document.getElementById("exportValBtn").addEventListener("click", () => {{
  const cols = [
    {{ name: "Status", width: 24, kind: "status" }},
    {{ name: "Familia", width: 22, kind: "text" }},
    {{ name: "Item", width: 8, kind: "int" }},
    {{ name: "Codigo", width: 18, kind: "code" }},
    {{ name: "Disciplina", width: 16, kind: "text" }},
    {{ name: "Descricao", width: 52, kind: "wrap" }},
    {{ name: "ValidacaoUsuario", width: 18, kind: "status" }},
    {{ name: "Observacao", width: 30, kind: "wrap" }},
    {{ name: "DocsNoEscopo", width: 14, kind: "int" }},
    {{ name: "DocsOutrosEscopos", width: 16, kind: "int" }},
    {{ name: "Documentos", width: 54, kind: "wrap" }},
  ];
  const rows = [];
  bomMissing.forEach(x => {{
    const v = valMap[x.codigo] || {{}};
    rows.push(["MISSING_FROM_MEMORIAL", "Ausente no Memorial", "", x.codigo, "", `Ocorrencias: ${{x.occurrences}}`, v.status || "", v.note || "", (x.files || []).length, 0, (x.files || []).join("; ")]);
  }});
  bomCatalog.forEach(x => {{
    const v = valMap[x.codigo] || {{}};
    const docs = [...(x.scopeDocs || []), ...(x.otherDocs || [])];
    const itemNum = (x.item !== null && x.item !== undefined && x.item !== "" && Number.isFinite(Number(x.item))) ? Number(x.item) : "";
    rows.push([x.status, x.family, itemNum, x.codigo, x.disciplina, x.descricao, v.status || "", v.note || "", Number(x.scopeDocCount || 0), Number(x.otherDocCount || 0), docs.join("; ")]);
  }});
  const blob = buildStyledXlsx("Validacao_BOM", cols, rows);
  downloadBlob(blob, `bom_validacao_${{(meta.scope || "all").replace(/[^A-Za-z0-9_-]+/g, "_")}}.xlsx`);
}});
document.getElementById("kpiBar").addEventListener("click", (e) => {{
  const k = e.target.closest("[data-kpi]");
  if (!k) return;
  const act = k.dataset.kpi;
  if (act === "pending") {{ document.getElementById("onlyPending").checked = true; renderTree(); }}
  else if (act === "all" || act === "ok") {{ document.getElementById("onlyPending").checked = false; renderTree(); }}
  else if (act === "bom_missing" && bomMissing.length) selectNode("bom", "MISSING:" + bomMissing[0].codigo);
  else if (act === "missing_docs" && missingRefs.length) selectNode("missing", missingRefs[0].docRef);
  else selectNode("overview", "overview");
}});
document.getElementById("treeSearch").addEventListener("input", renderTree);
document.getElementById("onlyPending").addEventListener("change", renderTree);

const lb = document.getElementById("lightbox");
const lbState = {{ mode: "crop", crop: "", pageImg: "", normBbox: null, zoom: 1.5 }};

function triggerLbPulse() {{
  const box = document.getElementById("lbPulseBox");
  if (!box || !lbState.normBbox) return;
  box.classList.remove("pulsing");
  void box.offsetWidth;
  box.classList.add("pulsing");
}}

function applySheetZoom(zoom, centerOnBox) {{
  const vp = document.getElementById("lbViewport");
  const img = document.getElementById("lbSheetImg");
  if (!vp || !img) return;
  lbState.zoom = Math.max(0.5, Math.min(4.0, zoom));
  const baseW = Math.max(400, vp.clientWidth - 28);
  img.style.width = Math.round(baseW * lbState.zoom) + "px";
  const zr = document.getElementById("lbZoomReset");
  if (zr) zr.textContent = Math.round(lbState.zoom * 100) + "%";
  if (centerOnBox && lbState.normBbox) {{
    const [nx0, ny0, nx1, ny1] = lbState.normBbox;
    const cx = (nx0 + nx1) / 2;
    const cy = (ny0 + ny1) / 2;
    requestAnimationFrame(() => {{
      const wrap = document.getElementById("lbSheetWrap");
      if (!wrap) return;
      const w = wrap.offsetWidth || img.offsetWidth;
      const h = wrap.offsetHeight || img.offsetHeight;
      vp.scrollLeft = Math.max(0, Math.round(w * cx - vp.clientWidth / 2));
      vp.scrollTop = Math.max(0, Math.round(h * cy - vp.clientHeight / 2));
    }});
  }}
}}

function setLbMode(mode) {{
  const hasSheet = Boolean(lbState.pageImg);
  lbState.mode = (mode === "sheet" && hasSheet) ? "sheet" : "crop";
  const isSheet = lbState.mode === "sheet";
  const vp = document.getElementById("lbViewport");
  const cropImg = document.getElementById("lbImg");
  const sheetWrap = document.getElementById("lbSheetWrap");
  const sheetImg = document.getElementById("lbSheetImg");
  const pulseBox = document.getElementById("lbPulseBox");
  const btnCrop = document.getElementById("lbModeCrop");
  const btnSheet = document.getElementById("lbModeSheet");
  const btnPulse = document.getElementById("lbPulseBtn");
  const btnZOut = document.getElementById("lbZoomOut");
  const btnZRst = document.getElementById("lbZoomReset");
  const btnZIn = document.getElementById("lbZoomIn");

  if (btnCrop) {{ btnCrop.style.display = hasSheet ? "inline-flex" : "none"; btnCrop.classList.toggle("active", !isSheet); }}
  if (btnSheet) {{ btnSheet.style.display = hasSheet ? "inline-flex" : "none"; btnSheet.classList.toggle("active", isSheet); }}
  [btnPulse, btnZOut, btnZRst, btnZIn].forEach(b => {{ if (b) b.style.display = isSheet ? "inline-flex" : "none"; }});

  if (vp) vp.classList.toggle("sheet-mode", isSheet);
  if (cropImg) cropImg.style.display = isSheet ? "none" : "block";
  if (sheetWrap) sheetWrap.style.display = isSheet ? "inline-block" : "none";

  if (isSheet && sheetImg) {{
    if (lbState.normBbox && pulseBox) {{
      const [nx0, ny0, nx1, ny1] = lbState.normBbox;
      const cx = (nx0 + nx1) / 2;
      const cy = (ny0 + ny1) / 2;
      const nw = Math.max(0.014, (nx1 - nx0) + 0.008);
      const nh = Math.max(0.014, (ny1 - ny0) + 0.008);
      pulseBox.style.left = (cx * 100) + "%";
      pulseBox.style.top = (cy * 100) + "%";
      pulseBox.style.width = (nw * 100) + "%";
      pulseBox.style.height = (nh * 100) + "%";
      pulseBox.style.display = "block";
    }} else if (pulseBox) {{
      pulseBox.style.display = "none";
    }}
    const onReady = () => {{
      applySheetZoom(1.6, true);
      triggerLbPulse();
    }};
    if (sheetImg.getAttribute("src") !== lbState.pageImg) {{
      sheetImg.onload = onReady;
      sheetImg.src = lbState.pageImg;
    }} else if (sheetImg.complete && sheetImg.naturalWidth > 0) {{
      onReady();
    }} else {{
      sheetImg.onload = onReady;
    }}
  }}
}}

function openLightbox(card, initialMode = "crop") {{
  lbState.crop = card.dataset.crop || "";
  lbState.pageImg = card.dataset.pageImg || "";
  const nbRaw = (card.dataset.normBbox || "").split(",").map(Number).filter(n => Number.isFinite(n));
  lbState.normBbox = nbRaw.length === 4 ? nbRaw : null;

  document.getElementById("lbImg").src = lbState.crop;
  document.getElementById("lbCaption").textContent = card.dataset.cap || "";
  const pdfLink = document.getElementById("lbPdfLink");
  const href = card.dataset.pdfHref || "";
  const page = card.dataset.pdfPage || "1";
  if (pdfLink) {{
    if (href) {{
      pdfLink.href = href;
      pdfLink.textContent = `Abrir PDF (p.${{page}})`;
      pdfLink.style.display = "inline-flex";
    }} else {{
      pdfLink.removeAttribute("href");
      pdfLink.style.display = "none";
    }}
  }}
  lb.classList.add("open");
  setLbMode(initialMode);
}}

document.getElementById("lbModeCrop").addEventListener("click", () => setLbMode("crop"));
document.getElementById("lbModeSheet").addEventListener("click", () => setLbMode("sheet"));
document.getElementById("lbPulseBtn").addEventListener("click", () => {{ applySheetZoom(lbState.zoom, true); triggerLbPulse(); }});
document.getElementById("lbZoomOut").addEventListener("click", () => applySheetZoom(lbState.zoom * 0.8, false));
document.getElementById("lbZoomReset").addEventListener("click", () => applySheetZoom(1.0, true));
document.getElementById("lbZoomIn").addEventListener("click", () => applySheetZoom(lbState.zoom * 1.25, false));

document.getElementById("rightPane").addEventListener("click", (e) => {{
  const chip = e.target.closest("[data-type][data-id]");
  if (chip) {{ selectNode(chip.dataset.type, chip.dataset.id); return; }}
  if (e.target.closest("a")) return;
  const sheetBtn = e.target.closest("[data-open-sheet]");
  const card = e.target.closest("[data-crop]");
  if (!card) return;
  openLightbox(card, sheetBtn ? "sheet" : "crop");
}});
document.getElementById("lbClose").addEventListener("click", () => lb.classList.remove("open"));
lb.addEventListener("click", (e) => {{ if (e.target === lb) lb.classList.remove("open"); }});
document.addEventListener("keydown", (e) => {{ if (e.key === "Escape") lb.classList.remove("open"); }});

// ---- 7002 Quantified BOM View ----
let qFilter = "all";
let qSelectedCode = null;
let qSort = {{ key: null, dir: 1 }};
const qColWidths = [56, 125, 165, 125, 270, 92, 65, 65, 150, 110];
let isResizingCol = false;
document.getElementById("qAllCount").textContent = String(quantifiedBom.length);

const _areaDocSet = new Set(areas.map(a => a.doc_code));
const _catByCode = new Map(bomCatalog.map(x => [x.codigo, x]));

function getQuantArea(r) {{
  if (r._areaText !== undefined) return {{ text: r._areaText, full: r._areaFull }};
  const cat = _catByCode.get(r.codigo);
  const scopeSet = new Set();
  Object.keys(r.qtyByScope || {{}}).forEach(sc => {{
    const s = String(sc || "").trim();
    if (s && s.toUpperCase() !== "ALL") scopeSet.add(s);
  }});
  (r.sources || []).forEach(src => {{
    const s = String(src.scope || "").trim();
    if (s && s.toUpperCase() !== "ALL") scopeSet.add(s);
  }});
  const matchedAreas = new Set();
  const checkDoc = (dc) => {{ if (dc && _areaDocSet.has(dc)) matchedAreas.add(dc); }};
  (r.sources || []).forEach(src => checkDoc(src.doc_code));
  (r.crops || []).forEach(c => checkDoc(c.doc_code));
  if (cat) {{
    (cat.scopeDocs || []).forEach(checkDoc);
    (cat.otherDocs || []).forEach(checkDoc);
  }}
  const scopes = Array.from(scopeSet);
  const areaList = Array.from(matchedAreas);
  const partsDisp = [];
  if (scopes.length) partsDisp.push(scopes.join(", "));
  if (areaList.length) {{
    partsDisp.push(areaList.length <= 2 ? areaList.join(", ") : `${{areaList.slice(0, 2).join(", ")}} +${{areaList.length - 2}} plantas`);
  }}
  const partsFull = [];
  if (scopes.length) partsFull.push(scopes.join(", "));
  if (areaList.length) partsFull.push(areaList.join(", "));
  const fallback = (cat && cat.disciplina) ? cat.disciplina : "";
  r._areaText = partsDisp.length ? partsDisp.join(" · ") : (fallback || "—");
  r._areaFull = partsFull.length ? partsFull.join(" · ") : fallback;
  return {{ text: r._areaText, full: r._areaFull }};
}}

function getFilteredQuantRows() {{
  const q = document.getElementById("qSearch").value || "";
  const list = quantifiedBom.filter(r => {{
    if (qFilter === "quant" && !(r.totalQty > 0)) return false;
    if (qFilter === "no_mem" && r.status !== "QUANTIFICADO_SEM_MEMORIAL") return false;
    const ar = getQuantArea(r);
    return matchesQuery([r.item, r.agrupamento, ar.full, ar.text, r.codigo, r.descricao, r.family, r.status].join(" "), q);
  }});
  if (qSort.key) {{
    const k = qSort.key, d = qSort.dir;
    list.sort((a, b) => {{
      if (k === "item" || k === "totalQty" || k === "sourceCount") {{
        const na = Number(a[k] ?? -1), nb = Number(b[k] ?? -1);
        return (na - nb) * d;
      }}
      const va = k === "validation"
        ? ((valMap[a.codigo] && valMap[a.codigo].status) || "")
        : (k === "area" ? getQuantArea(a).text : String(a[k] ?? ""));
      const vb = k === "validation"
        ? ((valMap[b.codigo] && valMap[b.codigo].status) || "")
        : (k === "area" ? getQuantArea(b).text : String(b[k] ?? ""));
      return va.localeCompare(vb, "pt-BR", {{ numeric: true, sensitivity: "base" }}) * d;
    }});
  }}
  return list;
}}

function renderQuantTable() {{
  const rows = getFilteredQuantRows();
  const wrap = document.getElementById("qTableWrap");
  if (!rows.length) {{
    wrap.innerHTML = '<div class="empty" style="margin:16px">Nenhum item corresponde ao filtro atual.</div>';
    return;
  }}
  const colsDef = [
    ["item", "Ítem", ""],
    ["agrupamento", "Agrupamento", ""],
    ["area", "Área", ""],
    ["codigo", "Cód. Eng.", ""],
    ["descricao", "Descrição", ""],
    ["totalQty", "Qtd. Total", "num"],
    ["unit", "Unid.", ""],
    ["sourceCount", "Fontes", "num"],
    ["status", "Status", ""],
    ["validation", "Validação", ""],
  ];
  const colgroup = `<colgroup>${{qColWidths.map(w => `<col style="width:${{w}}px">`).join("")}}</colgroup>`;
  const headers = colsDef.map(([k, lbl, cls], idx) => {{
    const ind = qSort.key === k ? (qSort.dir === 1 ? "▲" : "▼") : "";
    return `<th class="${{cls}}" data-sort-key="${{k}}" data-col-idx="${{idx}}">${{lbl}}<span class="sort-ind">${{ind}}</span><span class="col-resizer" data-resizer-idx="${{idx}}"></span></th>`;
  }}).join("");
  wrap.innerHTML = `<table class="q-table">${{colgroup}}<thead><tr>${{headers}}</tr></thead><tbody>${{rows.map(r => {{
    const v = valMap[r.codigo] || {{}};
    const vTxt = v.status ? `${{valIcon(r.codigo)}}${{v.status}}` : '<span class="muted">—</span>';
    const qtyTxt = r.totalQty > 0 ? Number(r.totalQty).toLocaleString("pt-BR", {{maximumFractionDigits: 3}}) : "—";
    const ar = getQuantArea(r);
    return `<tr class="${{qSelectedCode === r.codigo ? "selected" : ""}}" data-qcode="${{esc(r.codigo)}}">
      <td>${{r.item !== null && r.item !== undefined ? esc(r.item) : '<span class="muted">—</span>'}}</td>
      <td>${{esc(r.agrupamento)}}</td>
      <td title="${{esc(ar.full || ar.text)}}">${{esc(ar.text)}}</td>
      <td><code>${{esc(r.codigo)}}</code></td>
      <td title="${{esc(r.descricao)}}">${{esc(r.descricao)}}</td>
      <td class="num">${{esc(qtyTxt)}}</td>
      <td>${{esc(r.unit || "—")}}</td>
      <td class="num">${{esc(r.sourceCount)}}</td>
      <td><span class="badge b-${{esc(r.status)}}">${{esc(r.status)}}</span></td>
      <td>${{vTxt}}</td>
    </tr>`;
  }}).join("")}}</tbody></table>`;
}}

function renderQuantDetail(code) {{
  const pane = document.getElementById("qDetailPane");
  const r = quantifiedBom.find(x => x.codigo === code);
  if (!r) {{
    pane.innerHTML = '<div class="empty">Selecione um item da tabela.</div>';
    return;
  }}
  document.getElementById("qDetailTitle").textContent = `7002 · ${{r.codigo}}`;
  const curVal = valMap[r.codigo] || {{status: "", note: ""}};
  const scopePills = Object.entries(r.qtyByScope || {{}}).map(([sc, q]) =>
    `<span class="chip"><strong>${{esc(sc)}}:</strong> ${{Number(q).toLocaleString("pt-BR", {{maximumFractionDigits: 3}})}} ${{esc(r.unit)}}</span>`
  ).join("");
  const srcs = r.sources || [];
  const crops = r.crops || [];
  const srcTable = srcs.length ? `<table class="q-subtable"><colgroup><col style="width:95px"><col style="width:75px"><col style="width:55px"><col style="width:95px"><col style="width:58px"></colgroup><thead><tr>
    <th data-sub-sort="0">Documento<span class="sort-ind"></span><span class="col-resizer"></span></th>
    <th data-sub-sort="1">Local<span class="sort-ind"></span><span class="col-resizer"></span></th>
    <th data-sub-sort="2" class="num">Qtd<span class="sort-ind"></span><span class="col-resizer"></span></th>
    <th data-sub-sort="3">Escopo<span class="sort-ind"></span><span class="col-resizer"></span></th>
    <th>Link</th>
  </tr></thead><tbody>${{srcs.map(s => `<tr>
    <td title="${{esc(s.rel_path || '')}}"><strong>${{esc(s.doc_code || s.rel_path)}}</strong></td>
    <td title="${{esc(s.detail || '')}}">${{esc(s.location)}}</td>
    <td class="num">${{Number(s.qty).toLocaleString("pt-BR", {{maximumFractionDigits: 3}})}} ${{esc(s.unit)}}</td>
    <td>${{esc(s.scope)}}</td>
    <td>${{(s.rel_path || s.fileUri) ? openBtn(s.rel_path, s.fileUri, resolveAbsPath(s), "Abrir", "btn-link", s.page || null, getExt(s.rel_path || s.fileUri) === ".pdf") : "—"}}</td>
  </tr>`).join("")}}</tbody></table>` : '<div class="muted">Nenhuma quantidade extraída de LC, Típico ou Planilha para este código.</div>';

  const cropsHtml = crops.length ? `<div class="gallery-grid">${{crops.map(c => {{
    const pg = c.page || 1;
    const pdfHref = pdfPageUrl(c.rel_path, c.fileUri, pg, c.bbox || "");
    const sheetBtn = c.pageRelPath ? `<button type="button" class="btn-sheet" data-open-sheet="1">Na folha</button>` : "";
    const pdfBtn = pdfHref ? `<a class="btn-link" href="${{esc(pdfHref)}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(pg)}})</a>` : "";
    const nb = Array.isArray(c.normBbox) ? c.normBbox.join(",") : "";
    return `
    <div class="thumb-card" data-crop="${{esc(c.cropRelPath)}}" data-cap="${{esc((r.codigo) + ' · ' + (c.doc_code || '') + ' · ' + (c.location || ''))}}" data-pdf-href="${{esc(pdfHref)}}" data-pdf-page="${{esc(pg)}}" data-page-img="${{esc(c.pageRelPath || "")}}" data-norm-bbox="${{esc(nb)}}" data-bbox="${{esc(c.bbox || "")}}">
      <img src="${{esc(c.cropRelPath)}}" loading="lazy" alt="${{esc(c.doc_code || r.codigo)}}">
      <div class="thumb-cap"><span>${{esc(c.doc_code)}} · ${{esc(c.location)}}</span><span class="thumb-actions">${{sheetBtn}}${{pdfBtn}}</span></div>
    </div>`;
  }}).join("")}}</div>` : '<div class="muted">Sem recorte PDF com bbox para este item (execute com --with-crops ou item apenas de planilha).</div>';

  pane.innerHTML = `
    <div class="card">
      <h2><code>${{esc(r.codigo)}}</code><span class="badge b-${{esc(r.status)}}">${{esc(r.status)}}</span></h2>
      <div><strong>Ítem:</strong> ${{r.item !== null && r.item !== undefined ? esc(r.item) : "Sem cadastro"}} · <strong>${{esc(r.agrupamento)}}</strong> · Família: <strong>${{esc(r.family)}}</strong></div>
      <div style="margin-top:8px;padding:8px;background:#f8fafc;border:1px solid var(--soft);border-radius:6px;">${{esc(r.descricao)}}</div>
      <div style="margin-top:8px"><strong>Qtd. Total:</strong> ${{r.totalQty > 0 ? Number(r.totalQty).toLocaleString("pt-BR", {{maximumFractionDigits: 3}}) + " " + esc(r.unit) : "0"}}</div>
      ${{scopePills ? `<div style="margin-top:6px">${{scopePills}}</div>` : ""}}
      <div class="val-bar" data-qval-code="${{esc(r.codigo)}}">
        <strong>Checklist de Validação</strong>
        <div class="val-btns">
          <button class="val-btn ${{curVal.status==='VALIDADO'?'sel-VALIDADO':''}}" data-qval-set="VALIDADO">✅ Validado</button>
          <button class="val-btn ${{curVal.status==='REVISAR'?'sel-REVISAR':''}}" data-qval-set="REVISAR">⚠️ Revisar</button>
          <button class="val-btn ${{curVal.status==='REJEITAR'?'sel-REJEITAR':''}}" data-qval-set="REJEITAR">❌ Rejeitar</button>
          <button class="val-btn" data-qval-set="">Limpar</button>
        </div>
        <input type="text" class="val-note" id="qValNoteInput" placeholder="Observação..." value="${{esc(curVal.note || "")}}">
      </div>
    </div>
    <div class="card">
      <h3>Composição por Documento (${{srcs.length}} fonte(s))</h3>
      ${{srcTable}}
    </div>
    <div class="card">
      <h3>Evidências Visuais do Projeto (${{crops.length}})</h3>
      ${{cropsHtml}}
    </div>`;
}}

document.addEventListener("mousedown", (e) => {{
  const resizer = e.target.closest(".col-resizer");
  if (!resizer) return;
  e.preventDefault();
  e.stopPropagation();
  const th = resizer.closest("th");
  const tbl = th && th.closest("table");
  if (!tbl) return;
  const colIdx = Array.from(th.parentElement.children).indexOf(th);
  const cols = tbl.querySelectorAll("colgroup col");
  const targetCol = cols[colIdx];
  const startW = th.getBoundingClientRect().width;
  const startX = e.clientX;
  isResizingCol = true;
  const onMove = (mv) => {{
    const nextW = Math.max(45, Math.round(startW + (mv.clientX - startX)));
    if (targetCol) targetCol.style.width = nextW + "px";
    else th.style.width = nextW + "px";
    if (tbl.classList.contains("q-table") && colIdx < qColWidths.length) {{
      qColWidths[colIdx] = nextW;
    }}
  }};
  const onUp = () => {{
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    setTimeout(() => {{ isResizingCol = false; }}, 40);
  }};
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
}});

document.getElementById("qTableWrap").addEventListener("click", (e) => {{
  if (isResizingCol) return;
  const th = e.target.closest("th[data-sort-key]");
  if (th) {{
    const k = th.dataset.sortKey;
    if (qSort.key === k) qSort.dir = -qSort.dir;
    else {{ qSort.key = k; qSort.dir = (k === "totalQty" || k === "sourceCount") ? -1 : 1; }}
    renderQuantTable();
    return;
  }}
  const tr = e.target.closest("tr[data-qcode]");
  if (!tr) return;
  qSelectedCode = tr.dataset.qcode;
  renderQuantTable();
  renderQuantDetail(qSelectedCode);
}});

document.getElementById("qDetailPane").addEventListener("click", (e) => {{
  if (isResizingCol) return;
  const subTh = e.target.closest("th[data-sub-sort]");
  if (subTh) {{
    const tbl = subTh.closest("table");
    const tbody = tbl.querySelector("tbody");
    const cIdx = Number(subTh.dataset.subSort);
    const dir = subTh.dataset.dir === "asc" ? -1 : 1;
    subTh.dataset.dir = dir === 1 ? "asc" : "desc";
    tbl.querySelectorAll(".sort-ind").forEach(sp => sp.textContent = "");
    subTh.querySelector(".sort-ind").textContent = dir === 1 ? "▲" : "▼";
    const rows = Array.from(tbody.querySelectorAll("tr"));
    rows.sort((ra, rb) => ra.children[cIdx].textContent.trim().localeCompare(rb.children[cIdx].textContent.trim(), "pt-BR", {{ numeric: true, sensitivity: "base" }}) * dir);
    rows.forEach(rw => tbody.appendChild(rw));
    return;
  }}
  const sheetBtn = e.target.closest("[data-open-sheet]");
  const card = e.target.closest("[data-crop]");
  if (card && !e.target.closest("a")) {{
    openLightbox(card, sheetBtn ? "sheet" : "crop");
    return;
  }}
  const btn = e.target.closest("[data-qval-set]");
  if (!btn) return;
  const bar = btn.closest("[data-qval-code]");
  const code = bar.dataset.qvalCode;
  const st = btn.dataset.qvalSet;
  const noteEl = document.getElementById("qValNoteInput");
  const note = noteEl ? noteEl.value : "";
  if (!st && !note) delete valMap[code];
  else valMap[code] = {{status: st, note: note}};
  saveValMap();
  renderQuantTable();
  renderQuantDetail(code);
  renderTree();
}});
document.getElementById("qDetailPane").addEventListener("input", (e) => {{
  if (e.target && e.target.id === "qValNoteInput") {{
    const bar = e.target.closest("[data-qval-code]");
    const code = bar.dataset.qvalCode;
    const prev = valMap[code] || {{status: "", note: ""}};
    valMap[code] = {{status: prev.status, note: e.target.value}};
    saveValMap();
  }}
}});
document.getElementById("exportQuantBtn").addEventListener("click", () => {{
  const cols = [
    {{ name: "ITEM", width: 8, kind: "int" }},
    {{ name: "AGRUPAMENTO", width: 24, kind: "text" }},
    {{ name: "AREA", width: 28, kind: "wrap" }},
    {{ name: "COD_ENG", width: 18, kind: "code" }},
    {{ name: "DESCRICAO", width: 54, kind: "wrap" }},
    {{ name: "QTD_TOTAL", width: 14, kind: "dec" }},
    {{ name: "UNIDADE", width: 10, kind: "text" }},
    {{ name: "NO_MEMORIAL", width: 13, kind: "status" }},
    {{ name: "STATUS", width: 26, kind: "status" }},
    {{ name: "VALIDACAO_USUARIO", width: 16, kind: "status" }},
    {{ name: "OBSERVACAO", width: 28, kind: "wrap" }},
    {{ name: "FONTES_QTD", width: 12, kind: "int" }},
    {{ name: "DETALHAMENTO", width: 58, kind: "wrap" }},
  ];
  const rows = [];
  getFilteredQuantRows().forEach(r => {{
    const v = valMap[r.codigo] || {{}};
    const ar = getQuantArea(r);
    const det = (r.sources || []).map(s => `${{s.doc_code || s.rel_path}} ${{s.location}} (${{s.scope}}: ${{s.qty}} ${{s.unit}})`).join(" | ");
    const itemNum = (r.item !== null && r.item !== undefined && r.item !== "" && Number.isFinite(Number(r.item))) ? Number(r.item) : "";
    const qtyNum = r.totalQty > 0 ? Number(r.totalQty) : "";
    rows.push([
      itemNum,
      r.agrupamento, ar.full || ar.text || "", r.codigo, r.descricao,
      qtyNum, r.unit,
      r.inMemorial ? "SIM" : "NAO", r.status,
      v.status || "", v.note || "", Number(r.sourceCount || 0), det,
    ]);
  }});
  const blob = buildStyledXlsx("Lista_Quantificada", cols, rows);
  downloadBlob(blob, `bom_7002_quantificada_${{(meta.scope || "all").replace(/[^A-Za-z0-9_-]+/g, "_")}}.xlsx`);
}});

document.querySelectorAll(".mode-btn").forEach(btn => {{
  btn.addEventListener("click", () => {{
    const mode = btn.dataset.mode;
    document.querySelectorAll(".mode-btn").forEach(b => b.classList.toggle("active", b === btn));
    const isBom = mode === "bom7002";
    const isHookup = mode === "hookup";
    const isGraph = mode === "graph";
    const isPlan = mode === "plan2d";
    document.getElementById("explorerView").style.display = (!isBom && !isHookup && !isGraph && !isPlan) ? "grid" : "none";
    document.getElementById("bom7002View").classList.toggle("active", isBom);
    const hkV = document.getElementById("hookupView");
    if (hkV) hkV.classList.toggle("active", isHookup);
    document.getElementById("graphView").classList.toggle("active", isGraph);
    document.getElementById("plan2dView").classList.toggle("active", isPlan);
    if (isBom) {{
      renderQuantTable();
      if (!qSelectedCode) {{
        const first = getFilteredQuantRows()[0];
        if (first) {{ qSelectedCode = first.codigo; renderQuantTable(); renderQuantDetail(qSelectedCode); }}
      }}
    }}
    if (isHookup) {{
      renderHookupTable();
      if (hkSelectedItem == null && hookupItems.length) {{
        const first = getFilteredHookupRows()[0] || hookupItems[0];
        if (first) {{ hkSelectedItem = first.item; renderHookupTable(); renderHookupDetail(first.item); }}
      }}
    }}
    if (isGraph) {{
      ensureGraphInit();
      requestAnimationFrame(() => {{ resizeGraphCanvas(); fitGraphView(); drawGraph(); }});
    }}
    if (isPlan) {{
      ensurePlan2dInit();
      requestAnimationFrame(() => {{ if (!p2dState.selectedTag) fitPlanView(); else applyPlanTransform(); }});
    }}
  }});
}});
document.querySelectorAll(".q-pill[data-qfilter]").forEach(btn => {{
  btn.addEventListener("click", () => {{
    qFilter = btn.dataset.qfilter || "quant";
    document.querySelectorAll(".q-pill[data-qfilter]").forEach(b => b.classList.toggle("active", b === btn));
    renderQuantTable();
  }});
}});
document.getElementById("qSearch").addEventListener("input", renderQuantTable);

// ---- Interactive Offline Link Graph (Canvas HiDPI, Doc Map & 1-hop Ego View) ----
const G_COLORS = {{
  area: "#2563eb",
  lc: "#16a34a",
  typical: "#7c3aed",
  other: "#0d9488",
  missing: "#dc2626",
  tag: "#d97706",
  bom: "#0284c7",
}};
const G_LABELS = {{
  area: "Área / Planta",
  lc: "Lista de Cabos",
  typical: "Típico",
  other: "Outro Doc",
  missing: "Doc Faltante",
  tag: "TAG",
  bom: "Material 7002",
}};

const gState = {{
  inited: false,
  lens: "docs",
  onlyMissing: false,
  hiddenTypes: new Set(),
  searchQuery: "",
  egoCenterId: null,
  selectedId: null,
  hoveredId: null,
  nodes: [],
  edges: [],
  nodeById: new Map(),
  cam: {{ x: 0, y: 0, scale: 1 }},
  dragNode: null,
  panning: false,
  dragMoved: false,
  lastPtr: {{ x: 0, y: 0 }},
}};

const areaByDocCode = new Map(areas.map(a => [a.doc_code, a]));

function _docMetaByCode(code) {{
  const a = areaByDocCode.get(code);
  if (a) return {{ rel_path: a.rel_path || "", fileUri: a.fileUri || "", doc_title: a.doc_title || "" }};
  const lk = docLinks[code];
  if (lk) return {{ rel_path: lk.rel_path || "", fileUri: lk.fileUri || "", doc_title: lk.doc_title || "" }};
  return {{ rel_path: "", fileUri: "", doc_title: "" }};
}}

function buildDocGraph() {{
  const nodesMap = new Map();
  const edgesMap = new Map();
  const addNode = (id, type, label, extra = {{}}) => {{
    if (!nodesMap.has(id)) {{
      nodesMap.set(id, {{ id, type, label, degree: 0, x: 0, y: 0, ...extra }});
    }}
    return nodesMap.get(id);
  }};
  const addEdge = (src, dst, kind, tagSample) => {{
    if (src === dst || !nodesMap.has(src) || !nodesMap.has(dst)) return;
    const key = src < dst ? `${{src}}||${{dst}}||${{kind}}` : `${{dst}}||${{src}}||${{kind}}`;
    if (!edgesMap.has(key)) {{
      edgesMap.set(key, {{ source: src, target: dst, kind, weight: 0, samples: [], label: "" }});
    }}
    const e = edgesMap.get(key);
    e.weight += 1;
    if (tagSample && e.samples.length < 6 && !e.samples.includes(tagSample)) e.samples.push(tagSample);
  }};

  const docNodeId = (code, fallbackType) => {{
    if (areaByDocCode.has(code)) return "area:" + code;
    if (nodesMap.has("lc:" + code)) return "lc:" + code;
    if (nodesMap.has("typical:" + code)) return "typical:" + code;
    if (nodesMap.has("other:" + code)) return "other:" + code;
    return `${{fallbackType}}:${{code}}`;
  }};

  areas.forEach(a => {{
    addNode("area:" + a.doc_code, "area", a.doc_code, {{
      subtitle: a.doc_title || a.rel_path,
      rel_path: a.rel_path || "",
      fileUri: a.fileUri || "",
      tagCount: a.tagCount || 0,
      orphanCount: a.orphanCount || 0,
      navType: "area",
      navId: a.rel_path,
    }});
  }});

  trace.forEach(t => {{
    (t.cableLists || []).forEach(c => {{
      const dm = _docMetaByCode(c);
      addNode("lc:" + c, "lc", c, {{ subtitle: dm.doc_title || dm.rel_path, rel_path: dm.rel_path, fileUri: dm.fileUri }});
    }});
    (t.typicals || []).forEach(c => {{
      const dm = _docMetaByCode(c);
      addNode("typical:" + c, "typical", c, {{ subtitle: dm.doc_title || dm.rel_path, rel_path: dm.rel_path, fileUri: dm.fileUri }});
    }});
    (t.otherDocs || []).forEach(c => {{
      if (areaByDocCode.has(c)) return;
      const dm = _docMetaByCode(c);
      addNode("other:" + c, "other", c, {{ subtitle: dm.doc_title || dm.rel_path, rel_path: dm.rel_path, fileUri: dm.fileUri }});
    }});
  }});

  quantifiedBom.forEach(q => {{
    (q.sources || []).forEach(s => {{
      const dc = s.doc_code || "";
      if (!dc || areaByDocCode.has(dc)) return;
      const up = dc.toUpperCase();
      if (up.includes("-LC ") || up.includes("-LC-")) {{
        addNode("lc:" + dc, "lc", dc, {{ subtitle: s.rel_path || "", rel_path: s.rel_path || "", fileUri: s.fileUri || "" }});
      }} else if (up.includes("-ZH ") || up.includes("-ZH-")) {{
        addNode("typical:" + dc, "typical", dc, {{ subtitle: s.rel_path || "", rel_path: s.rel_path || "", fileUri: s.fileUri || "" }});
      }} else {{
        addNode("other:" + dc, "other", dc, {{ subtitle: s.rel_path || "", rel_path: s.rel_path || "", fileUri: s.fileUri || "" }});
      }}
    }});
  }});

  trace.forEach(t => {{
    const aIds = (t.areas || []).map(c => "area:" + c).filter(id => nodesMap.has(id));
    const lcIds = (t.cableLists || []).map(c => "lc:" + c).filter(id => nodesMap.has(id));
    const tyIds = (t.typicals || []).map(c => "typical:" + c).filter(id => nodesMap.has(id));
    const odIds = (t.otherDocs || []).map(c => docNodeId(c, "other")).filter(id => nodesMap.has(id));
    aIds.forEach(aid => {{
      lcIds.forEach(lid => addEdge(aid, lid, "trace", t.tag));
      tyIds.forEach(tid => addEdge(aid, tid, "trace", t.tag));
      odIds.forEach(oid => addEdge(aid, oid, "trace", t.tag));
    }});
    lcIds.forEach(lid => {{
      tyIds.forEach(tid => addEdge(lid, tid, "trace", t.tag));
    }});
  }});

  missingRefs.forEach(r => {{
    const mid = "missing:" + r.docRef;
    addNode(mid, "missing", r.docRef, {{
      subtitle: (r.doc_title ? `${{r.doc_title}} · ` : "") + `Citado em ${{r.citationCount || 0}} local(is)`,
      navType: "missing",
      navId: r.docRef,
    }});
    (r.citedInLinks || []).forEach(l => {{
      const dc = l.doc_code || "";
      if (!dc) return;
      const cid = docNodeId(dc, "other");
      if (!nodesMap.has(cid)) {{
        addNode(cid, "other", dc, {{ subtitle: l.doc_title || l.rel_path || "", rel_path: l.rel_path || "", fileUri: l.fileUri || "" }});
      }}
      addEdge(cid, mid, "missing", r.docRef);
    }});
  }});

  const edges = Array.from(edgesMap.values());
  edges.forEach(e => {{
    const s = nodesMap.get(e.source), d = nodesMap.get(e.target);
    if (s) s.degree++;
    if (d) d.degree++;
    e.label = e.kind === "missing" ? "Faltante" : `${{e.weight}} TAG${{e.weight > 1 ? "s" : ""}}`;
  }});

  let nodes = Array.from(nodesMap.values()).filter(n => n.type !== "other" || n.degree > 0);
  const keptIds = new Set(nodes.map(n => n.id));
  const keptEdges = edges.filter(e => keptIds.has(e.source) && keptIds.has(e.target));
  return {{ nodes, edges: keptEdges }};
}}

function buildEgoGraph(centerId) {{
  const nodesMap = new Map();
  const edges = [];
  const addNode = (id, type, label, extra = {{}}) => {{
    if (!nodesMap.has(id)) nodesMap.set(id, {{ id, type, label, degree: 0, x: 0, y: 0, ...extra }});
    return nodesMap.get(id);
  }};
  const addEdge = (src, dst, kind, label) => {{
    if (src === dst || !nodesMap.has(src) || !nodesMap.has(dst)) return;
    if (edges.some(e => (e.source === src && e.target === dst) || (e.source === dst && e.target === src))) return;
    edges.push({{ source: src, target: dst, kind, weight: 1, label: label || "", samples: [] }});
    nodesMap.get(src).degree++;
    nodesMap.get(dst).degree++;
  }};

  const MAX_NEIGHBORS = 45;
  const canAdd = () => nodesMap.size <= MAX_NEIGHBORS;
  const [prefix, ...rest] = String(centerId || "").split(":");
  const key = rest.join(":");

  if (prefix === "tag") {{
    const t = traceByTag.get(key);
    if (!t) return buildDocGraph();
    const cid = "tag:" + t.tag;
    addNode(cid, "tag", t.tag, {{ subtitle: t.meaning || "", navType: "tag", navId: t.tag, isCenter: true }});
    (t.areas || []).forEach(c => {{
      if (!canAdd()) return;
      const a = areaByDocCode.get(c);
      addNode("area:" + c, "area", c, {{ subtitle: (a && a.doc_title) || "", rel_path: (a && a.rel_path) || "", fileUri: (a && a.fileUri) || "", navType: "area", navId: (a && a.rel_path) || "" }});
      addEdge(cid, "area:" + c, "trace", "Planta");
    }});
    (t.cableLists || []).forEach(c => {{
      if (!canAdd()) return;
      const dm = _docMetaByCode(c);
      addNode("lc:" + c, "lc", c, {{ subtitle: dm.doc_title, rel_path: dm.rel_path, fileUri: dm.fileUri }});
      addEdge(cid, "lc:" + c, "trace", "LC");
    }});
    (t.typicals || []).forEach(c => {{
      if (!canAdd()) return;
      const dm = _docMetaByCode(c);
      addNode("typical:" + c, "typical", c, {{ subtitle: dm.doc_title, rel_path: dm.rel_path, fileUri: dm.fileUri }});
      addEdge(cid, "typical:" + c, "trace", "Típico");
    }});
    const tagDocs = new Set([...(t.areas || []), ...(t.cableLists || []), ...(t.typicals || [])]);
    quantifiedBom.filter(q => q.totalQty > 0 && (q.sources || []).some(s => tagDocs.has(s.doc_code))).slice(0, 12).forEach(q => {{
      if (!canAdd()) return;
      addNode("bom:" + q.codigo, "bom", q.codigo, {{ subtitle: q.descricao || "", navType: "bom7002", navId: q.codigo }});
      addEdge(cid, "bom:" + q.codigo, "bom", `${{q.totalQty}} ${{q.unit}}`);
    }});
  }} else if (prefix === "bom") {{
    const q = quantifiedBom.find(x => x.codigo === key);
    if (!q) return buildDocGraph();
    const cid = "bom:" + q.codigo;
    addNode(cid, "bom", q.codigo, {{ subtitle: q.descricao || "", navType: "bom7002", navId: q.codigo, isCenter: true }});
    (q.sources || []).forEach(s => {{
      if (!canAdd()) return;
      const dc = s.doc_code || s.rel_path || "";
      if (!dc) return;
      const up = dc.toUpperCase();
      const ntype = areaByDocCode.has(dc) ? "area" : (up.includes("-LC") ? "lc" : (up.includes("-ZH") ? "typical" : "other"));
      const nid = `${{ntype}}:${{dc}}`;
      addNode(nid, ntype, dc, {{ subtitle: s.rel_path || "", rel_path: s.rel_path || "", fileUri: s.fileUri || "", navType: ntype === "area" ? "area" : "", navId: ntype === "area" ? s.rel_path : "" }});
      addEdge(cid, nid, "bom", `${{s.qty}} ${{s.unit}}`);
    }});
  }} else if (prefix === "missing") {{
    const r = missingRefByCode.get(key);
    if (!r) return buildDocGraph();
    const cid = "missing:" + r.docRef;
    addNode(cid, "missing", r.docRef, {{ subtitle: `Faltante (${{r.citationCount || 0}} cit.)`, navType: "missing", navId: r.docRef, isCenter: true }});
    (r.citedInLinks || []).forEach(l => {{
      if (!canAdd()) return;
      const dc = l.doc_code || l.rel_path || "";
      if (!dc) return;
      const ntype = areaByDocCode.has(dc) ? "area" : "other";
      const nid = `${{ntype}}:${{dc}}`;
      addNode(nid, ntype, dc, {{ subtitle: l.doc_title || l.rel_path || "", rel_path: l.rel_path || "", fileUri: l.fileUri || "", navType: ntype === "area" ? "area" : "", navId: ntype === "area" ? l.rel_path : "" }});
      addEdge(cid, nid, "missing", "Citado em");
    }});
  }} else {{
    // Document center: area / lc / typical / other
    const docCode = key;
    const dm = _docMetaByCode(docCode);
    const ctype = areaByDocCode.has(docCode) ? "area" : (prefix || "other");
    const cid = `${{ctype}}:${{docCode}}`;
    const aObj = areaByDocCode.get(docCode);
    addNode(cid, ctype, docCode, {{
      subtitle: dm.doc_title || dm.rel_path,
      rel_path: dm.rel_path,
      fileUri: dm.fileUri,
      navType: aObj ? "area" : "",
      navId: aObj ? aObj.rel_path : "",
      isCenter: true,
    }});
    // Connected docs from doc graph
    const dg = buildDocGraph();
    const dgMap = new Map(dg.nodes.map(n => [n.id, n]));
    dg.edges.forEach(e => {{
      if (!canAdd()) return;
      if (e.source === cid || e.target === cid) {{
        const oid = e.source === cid ? e.target : e.source;
        const on = dgMap.get(oid);
        if (on) {{
          addNode(on.id, on.type, on.label, {{ ...on, degree: 0 }});
          addEdge(cid, on.id, e.kind, e.label);
        }}
      }}
    }});
    // Direct TAGs in this document
    const relTags = aObj ? (aObj.tags || []) : trace.filter(t => (t.cableLists || []).includes(docCode) || (t.typicals || []).includes(docCode) || (t.otherDocs || []).includes(docCode));
    relTags.slice(0, 18).forEach(t => {{
      if (!canAdd()) return;
      addNode("tag:" + t.tag, "tag", t.tag, {{ subtitle: t.meaning || "", navType: "tag", navId: t.tag }});
      addEdge(cid, "tag:" + t.tag, "trace", t.status || "TAG");
    }});
    // Direct BOM items quantified in this document
    quantifiedBom.filter(q => (q.sources || []).some(s => s.doc_code === docCode)).slice(0, 14).forEach(q => {{
      if (!canAdd()) return;
      const src = (q.sources || []).find(s => s.doc_code === docCode);
      addNode("bom:" + q.codigo, "bom", q.codigo, {{ subtitle: q.descricao || "", navType: "bom7002", navId: q.codigo }});
      addEdge(cid, "bom:" + q.codigo, "bom", src ? `${{src.qty}} ${{src.unit}}` : `${{q.totalQty}} ${{q.unit}}`);
    }});
  }}
  return {{ nodes: Array.from(nodesMap.values()), edges }};
}}

function layoutGraph(nodes, edges, isEgo) {{
  if (!nodes.length) return;
  if (isEgo) {{
    const center = nodes.find(n => n.isCenter) || nodes[0];
    center.x = 0;
    center.y = 0;
    const others = nodes.filter(n => n !== center);
    const typeOrder = {{ area: 0, lc: 1, typical: 2, other: 3, missing: 4, bom: 5, tag: 6 }};
    others.sort((a, b) => (typeOrder[a.type] ?? 9) - (typeOrder[b.type] ?? 9) || a.label.localeCompare(b.label));
    const n = others.length;
    const ring1 = n <= 18 ? n : Math.ceil(n * 0.45);
    others.forEach((nd, i) => {{
      const inner = i < ring1;
      const count = inner ? ring1 : (n - ring1);
      const idx = inner ? i : (i - ring1);
      const rad = inner ? Math.max(190, count * 16) : Math.max(320, count * 17);
      const ang = (2 * Math.PI * idx) / Math.max(1, count) - Math.PI / 2;
      nd.x = Math.cos(ang) * rad;
      nd.y = Math.sin(ang) * rad;
    }});
    return;
  }}

  // Deterministic column-seeded init + 120 fast force-directed iterations
  const cols = {{ area: -360, lc: -90, typical: 180, other: 390, missing: 40 }};
  const buckets = {{}};
  nodes.forEach(n => {{
    const b = buckets[n.type] || (buckets[n.type] = []);
    b.push(n);
  }});
  Object.entries(buckets).forEach(([tp, list]) => {{
    list.sort((a, b) => b.degree - a.degree || a.label.localeCompare(b.label));
    const cx = cols[tp] ?? 0;
    const step = tp === "missing" ? 95 : 68;
    list.forEach((n, idx) => {{
      if (tp === "missing") {{
        n.x = cx + (idx - (list.length - 1) / 2) * step;
        n.y = -320 - (idx % 2) * 55;
      }} else {{
        n.x = cx + ((idx % 2) - 0.5) * 45;
        n.y = (idx - (list.length - 1) / 2) * step;
      }}
      n.vx = 0;
      n.vy = 0;
    }});
  }});

  const nMap = new Map(nodes.map(n => [n.id, n]));
  const N = nodes.length;
  const kRep = 42000;
  const kAttr = 0.012;
  const restLen = 175;
  for (let iter = 0; iter < 120; iter++) {{
    const cool = 1 - iter / 130;
    for (let i = 0; i < N; i++) {{
      const a = nodes[i];
      for (let j = i + 1; j < N; j++) {{
        const b = nodes[j];
        let dx = a.x - b.x;
        let dy = a.y - b.y;
        let d2 = dx * dx + dy * dy + 25;
        const d = Math.sqrt(d2);
        const f = (kRep / d2) * cool;
        const fx = (dx / d) * f;
        const fy = (dy / d) * f;
        a.vx += fx; a.vy += fy;
        b.vx -= fx; b.vy -= fy;
      }}
    }}
    for (const e of edges) {{
      const a = nMap.get(e.source), b = nMap.get(e.target);
      if (!a || !b) continue;
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const d = Math.sqrt(dx * dx + dy * dy) || 1;
      const f = (d - restLen) * kAttr * cool;
      const fx = (dx / d) * f;
      const fy = (dy / d) * f;
      a.vx += fx; a.vy += fy;
      b.vx -= fx; b.vy -= fy;
    }}
    for (const n of nodes) {{
      n.vx = (n.vx - n.x * 0.002) * 0.65;
      n.vy = (n.vy - n.y * 0.002) * 0.65;
      n.x += Math.max(-28, Math.min(28, n.vx));
      n.y += Math.max(-28, Math.min(28, n.vy));
    }}
  }}
}}

function rebuildGraph() {{
  const raw = (gState.lens === "ego" && gState.egoCenterId) ? buildEgoGraph(gState.egoCenterId) : buildDocGraph();
  let nodes = raw.nodes.filter(n => !gState.hiddenTypes.has(n.type));
  let kept = new Set(nodes.map(n => n.id));
  let edges = raw.edges.filter(e => kept.has(e.source) && kept.has(e.target));

  if (gState.lens === "docs" && gState.onlyMissing) {{
    const missIds = new Set(nodes.filter(n => n.type === "missing").map(n => n.id));
    const keepMiss = new Set(missIds);
    edges.forEach(e => {{
      if (missIds.has(e.source) || missIds.has(e.target)) {{
        keepMiss.add(e.source);
        keepMiss.add(e.target);
      }}
    }});
    nodes = nodes.filter(n => keepMiss.has(n.id));
    edges = edges.filter(e => keepMiss.has(e.source) && keepMiss.has(e.target));
  }}

  layoutGraph(nodes, edges, gState.lens === "ego");
  gState.nodes = nodes;
  gState.edges = edges;
  gState.nodeById = new Map(nodes.map(n => [n.id, n]));
  if (gState.selectedId && !gState.nodeById.has(gState.selectedId)) {{
    gState.selectedId = (gState.lens === "ego" && gState.egoCenterId && gState.nodeById.has(gState.egoCenterId)) ? gState.egoCenterId : null;
  }}
  const st = document.getElementById("gStats");
  if (st) st.textContent = `${{nodes.length}} nós · ${{edges.length}} links`;
  fitGraphView();
  drawGraph();
  renderGraphDetail();
}}

function resizeGraphCanvas() {{
  const stage = document.getElementById("gStage");
  const cv = document.getElementById("graphCanvas");
  if (!stage || !cv) return;
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(300, stage.clientWidth);
  const h = Math.max(260, stage.clientHeight);
  cv.width = Math.round(w * dpr);
  cv.height = Math.round(h * dpr);
}}

function fitGraphView() {{
  const stage = document.getElementById("gStage");
  if (!stage || !gState.nodes.length) return;
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  gState.nodes.forEach(n => {{
    if (n.x < minX) minX = n.x;
    if (n.x > maxX) maxX = n.x;
    if (n.y < minY) minY = n.y;
    if (n.y > maxY) maxY = n.y;
  }});
  const w = Math.max(300, stage.clientWidth);
  const h = Math.max(260, stage.clientHeight);
  const spanX = Math.max(200, maxX - minX + 180);
  const spanY = Math.max(200, maxY - minY + 140);
  gState.cam.scale = Math.max(0.22, Math.min(1.6, Math.min(w / spanX, h / spanY)));
  gState.cam.x = w / 2 - ((minX + maxX) / 2) * gState.cam.scale;
  gState.cam.y = h / 2 - ((minY + maxY) / 2) * gState.cam.scale;
}}

function screenToWorld(sx, sy) {{
  return {{
    x: (sx - gState.cam.x) / gState.cam.scale,
    y: (sy - gState.cam.y) / gState.cam.scale,
  }};
}}

function nodeRadius(n) {{
  if (n.isCenter) return 18;
  return Math.max(9, Math.min(20, 8 + Math.sqrt(n.degree || 0) * 2.6));
}}

function hitTestGraph(sx, sy) {{
  const pt = screenToWorld(sx, sy);
  for (let i = gState.nodes.length - 1; i >= 0; i--) {{
    const n = gState.nodes[i];
    const r = nodeRadius(n) + 5 / gState.cam.scale;
    const dx = pt.x - n.x, dy = pt.y - n.y;
    if (dx * dx + dy * dy <= r * r) return n;
  }}
  return null;
}}

function drawGraph() {{
  const cv = document.getElementById("graphCanvas");
  if (!cv) return;
  const ctx = cv.getContext("2d");
  if (!ctx) return;
  const dpr = window.devicePixelRatio || 1;
  const w = cv.width / dpr;
  const h = cv.height / dpr;
  ctx.save();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  ctx.translate(gState.cam.x, gState.cam.y);
  ctx.scale(gState.cam.scale, gState.cam.scale);

  const sel = gState.selectedId;
  const selNeighbors = new Set();
  if (sel) {{
    selNeighbors.add(sel);
    gState.edges.forEach(e => {{
      if (e.source === sel) selNeighbors.add(e.target);
      if (e.target === sel) selNeighbors.add(e.source);
    }});
  }}
  const q = gState.searchQuery.trim();
  const matchSet = new Set();
  if (q) {{
    gState.nodes.forEach(n => {{
      if (matchesQuery(`${{n.label}} ${{n.subtitle || ""}}`, q)) matchSet.add(n.id);
    }});
  }}

  // Draw edges
  for (const e of gState.edges) {{
    const a = gState.nodeById.get(e.source);
    const b = gState.nodeById.get(e.target);
    if (!a || !b) continue;
    const incident = !sel || e.source === sel || e.target === sel;
    ctx.save();
    ctx.globalAlpha = incident ? (e.kind === "missing" ? 0.85 : 0.65) : 0.1;
    ctx.strokeStyle = e.kind === "missing" ? "#dc2626" : (e.kind === "bom" ? "#0284c7" : "#64748b");
    ctx.lineWidth = Math.max(1.1, Math.min(4.5, 1 + Math.log2((e.weight || 1) + 1) * 0.9)) / Math.sqrt(gState.cam.scale);
    if (e.kind === "missing") ctx.setLineDash([6 / gState.cam.scale, 4 / gState.cam.scale]);
    ctx.beginPath();
    ctx.moveTo(a.x, a.y);
    ctx.lineTo(b.x, b.y);
    ctx.stroke();
    if (e.label && (gState.lens === "ego" || (sel && incident && gState.cam.scale >= 0.7))) {{
      const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
      ctx.setLineDash([]);
      ctx.font = `${{Math.max(9, Math.min(11, 10 / Math.sqrt(gState.cam.scale)))}}px system-ui, sans-serif`;
      ctx.fillStyle = e.kind === "missing" ? "#b91c1c" : "#334155";
      ctx.textAlign = "center";
      ctx.fillText(e.label, mx, my - 3);
    }}
    ctx.restore();
  }}

  // Draw nodes
  for (const n of gState.nodes) {{
    const r = nodeRadius(n);
    const active = !sel || selNeighbors.has(n.id);
    const isSel = n.id === sel;
    const isHov = n.id === gState.hoveredId;
    const isMatch = matchSet.has(n.id);
    ctx.save();
    ctx.globalAlpha = active || isMatch ? 1.0 : 0.18;

    if (isMatch) {{
      ctx.beginPath();
      ctx.arc(n.x, n.y, r + 6, 0, Math.PI * 2);
      ctx.strokeStyle = "#f59e0b";
      ctx.lineWidth = 3.5;
      ctx.stroke();
    }}
    if (isSel || isHov) {{
      ctx.beginPath();
      ctx.arc(n.x, n.y, r + 4, 0, Math.PI * 2);
      ctx.fillStyle = isSel ? "rgba(37, 99, 235, 0.22)" : "rgba(15, 23, 42, 0.12)";
      ctx.fill();
    }}

    ctx.beginPath();
    ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
    ctx.fillStyle = G_COLORS[n.type] || "#475569";
    ctx.fill();
    ctx.lineWidth = isSel ? 2.8 : 1.8;
    ctx.strokeStyle = "#ffffff";
    if (n.type === "missing") {{
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = "#fee2e2";
    }}
    ctx.stroke();

    if (gState.cam.scale >= 0.42 || active || isMatch || n.degree >= 3) {{
      ctx.setLineDash([]);
      ctx.font = `${{isSel || n.isCenter ? "700" : "600"}} ${{Math.max(10, Math.min(12.5, 11 / Math.sqrt(gState.cam.scale)))}}px system-ui, sans-serif`;
      ctx.textAlign = "center";
      ctx.fillStyle = "#0f172a";
      ctx.fillText(n.label, n.x, n.y + r + 13);
    }}
    ctx.restore();
  }}
  ctx.restore();
}}

function renderGraphDetail() {{
  const pane = document.getElementById("gDetailPane");
  const title = document.getElementById("gDetailTitle");
  if (!pane) return;
  const n = gState.selectedId ? gState.nodeById.get(gState.selectedId) : null;
  if (!n) {{
    if (title) title.textContent = "Inspetor do Grafo";
    pane.innerHTML = '<div class="empty">Clique em qualquer nó do grafo para ver conexões e abrir no Explorador. Duplo clique foca a vizinhança (1-hop).</div>';
    return;
  }}
  if (title) title.textContent = `${{G_LABELS[n.type] || n.type}} · ${{n.label}}`;

  const neighByType = new Map();
  let connCount = 0;
  gState.edges.forEach(e => {{
    if (e.source !== n.id && e.target !== n.id) return;
    const oid = e.source === n.id ? e.target : e.source;
    const on = gState.nodeById.get(oid);
    if (!on) return;
    connCount++;
    if (!neighByType.has(on.type)) neighByType.set(on.type, []);
    neighByType.get(on.type).push({{ node: on, edge: e }});
  }});

  const navBtn = n.navType === "bom7002"
    ? `<button type="button" class="crumb-back" data-gjump="bom7002" data-gid="${{esc(n.navId)}}">Abrir na 7002</button>`
    : (n.navType ? `<button type="button" class="crumb-back" data-gjump="${{esc(n.navType)}}" data-gid="${{esc(n.navId)}}">Abrir no Explorador</button>` : "");
  const origBtn = (n.rel_path || n.fileUri)
    ? openBtn(n.rel_path, n.fileUri, resolveAbsPath(n), "Abrir original", "btn-link", 1, getExt(n.rel_path || n.fileUri) === ".pdf")
    : "";

  let neighHtml = "";
  neighByType.forEach((items, tp) => {{
    items.sort((a, b) => (b.edge.weight || 0) - (a.edge.weight || 0) || a.node.label.localeCompare(b.node.label));
    neighHtml += `<div class="card"><h3>${{esc(G_LABELS[tp] || tp)}} (${{items.length}})</h3><div>${{items.map(it =>
      `<button type="button" class="chip" data-gsel="${{esc(it.node.id)}}"><span class="g-swatch" style="background:${{G_COLORS[tp] || '#64748b'}}"></span><strong>${{esc(it.node.label)}}</strong>${{it.edge.label ? ` <span class="muted">${{esc(it.edge.label)}}</span>` : ""}}</button>`
    ).join("")}}</div></div>`;
  }});

  pane.innerHTML = `
    <div class="card">
      <h2><span class="g-swatch" style="width:12px;height:12px;background:${{G_COLORS[n.type] || '#64748b'}}"></span><span>${{esc(n.label)}}</span></h2>
      <div class="muted">${{esc(G_LABELS[n.type] || n.type)}} · ${{connCount}} conexão(ões) visível(is)</div>
      ${{n.subtitle ? `<div style="margin-top:6px;font-size:12.5px">${{esc(n.subtitle)}}</div>` : ""}}
      <div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
        <button type="button" class="btn-link" data-gego="${{esc(n.id)}}">Focar vizinhança (1-hop)</button>
        ${{navBtn}}
        ${{origBtn}}
      </div>
    </div>
    ${{neighHtml || '<div class="empty">Sem conexões visíveis com os filtros atuais.</div>'}}`;
}}

function focusEgoNode(nodeId) {{
  gState.egoCenterId = nodeId;
  gState.selectedId = nodeId;
  gState.lens = "ego";
  document.querySelectorAll(".q-pill[data-glens]").forEach(b => b.classList.toggle("active", b.dataset.glens === "ego"));
  rebuildGraph();
}}

function ensureGraphInit() {{
  if (gState.inited) return;
  gState.inited = true;
  resizeGraphCanvas();
  rebuildGraph();

  const cv = document.getElementById("graphCanvas");
  if (!cv) return;

  cv.addEventListener("wheel", (e) => {{
    e.preventDefault();
    const rect = cv.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.15 : 0.87;
    const next = Math.max(0.18, Math.min(4.0, gState.cam.scale * factor));
    gState.cam.x = sx - ((sx - gState.cam.x) / gState.cam.scale) * next;
    gState.cam.y = sy - ((sy - gState.cam.y) / gState.cam.scale) * next;
    gState.cam.scale = next;
    drawGraph();
  }}, {{ passive: false }});

  cv.addEventListener("mousedown", (e) => {{
    const rect = cv.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    gState.lastPtr = {{ x: sx, y: sy }};
    gState.dragMoved = false;
    const hit = hitTestGraph(sx, sy);
    if (hit) {{
      gState.dragNode = hit;
      cv.classList.add("dragging");
    }} else {{
      gState.panning = true;
      cv.classList.add("dragging");
    }}
  }});

  window.addEventListener("mousemove", (e) => {{
    if (!document.getElementById("graphView").classList.contains("active")) return;
    const rect = cv.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    if (gState.dragNode) {{
      const dx = (sx - gState.lastPtr.x) / gState.cam.scale;
      const dy = (sy - gState.lastPtr.y) / gState.cam.scale;
      if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) gState.dragMoved = true;
      gState.dragNode.x += dx;
      gState.dragNode.y += dy;
      gState.lastPtr = {{ x: sx, y: sy }};
      drawGraph();
      return;
    }}
    if (gState.panning) {{
      const dx = sx - gState.lastPtr.x;
      const dy = sy - gState.lastPtr.y;
      if (Math.abs(dx) > 1 || Math.abs(dy) > 1) gState.dragMoved = true;
      gState.cam.x += dx;
      gState.cam.y += dy;
      gState.lastPtr = {{ x: sx, y: sy }};
      drawGraph();
      return;
    }}
    const hit = hitTestGraph(sx, sy);
    const nextHov = hit ? hit.id : null;
    if (nextHov !== gState.hoveredId) {{
      gState.hoveredId = nextHov;
      cv.classList.toggle("pointer", Boolean(hit));
      drawGraph();
    }}
  }});

  window.addEventListener("mouseup", () => {{
    if (gState.dragNode && !gState.dragMoved) {{
      gState.selectedId = gState.dragNode.id;
      drawGraph();
      renderGraphDetail();
    }} else if (gState.panning && !gState.dragMoved) {{
      gState.selectedId = null;
      drawGraph();
      renderGraphDetail();
    }}
    gState.dragNode = null;
    gState.panning = false;
    cv.classList.remove("dragging");
  }});

  cv.addEventListener("dblclick", (e) => {{
    const rect = cv.getBoundingClientRect();
    const hit = hitTestGraph(e.clientX - rect.left, e.clientY - rect.top);
    if (hit) focusEgoNode(hit.id);
  }});

  document.querySelectorAll(".q-pill[data-glens]").forEach(b => {{
    b.addEventListener("click", () => {{
      const lens = b.dataset.glens || "docs";
      if (lens === "ego" && !gState.egoCenterId) {{
        gState.egoCenterId = gState.selectedId || (gState.nodes[0] && gState.nodes[0].id) || null;
      }}
      gState.lens = lens;
      document.querySelectorAll(".q-pill[data-glens]").forEach(x => x.classList.toggle("active", x === b));
      rebuildGraph();
    }});
  }});

  document.getElementById("gOnlyMissingBtn").addEventListener("click", (e) => {{
    gState.onlyMissing = !gState.onlyMissing;
    e.currentTarget.classList.toggle("active", gState.onlyMissing);
    if (gState.lens !== "docs") {{
      gState.lens = "docs";
      document.querySelectorAll(".q-pill[data-glens]").forEach(x => x.classList.toggle("active", x.dataset.glens === "docs"));
    }}
    rebuildGraph();
  }});

  document.querySelectorAll(".g-leg-btn[data-gtype]").forEach(b => {{
    b.addEventListener("click", () => {{
      const tp = b.dataset.gtype;
      if (gState.hiddenTypes.has(tp)) gState.hiddenTypes.delete(tp);
      else gState.hiddenTypes.add(tp);
      b.classList.toggle("off", gState.hiddenTypes.has(tp));
      rebuildGraph();
    }});
  }});

  const gSearchEl = document.getElementById("gSearch");
  gSearchEl.addEventListener("input", () => {{
    gState.searchQuery = gSearchEl.value || "";
    const q = gState.searchQuery.trim();
    if (q) {{
      const hits = gState.nodes.filter(n => matchesQuery(`${{n.label}} ${{n.subtitle || ""}}`, q));
      if (hits.length === 1) {{
        const stage = document.getElementById("gStage");
        gState.selectedId = hits[0].id;
        gState.cam.x = (stage.clientWidth / 2) - hits[0].x * gState.cam.scale;
        gState.cam.y = (stage.clientHeight / 2) - hits[0].y * gState.cam.scale;
        renderGraphDetail();
      }}
    }}
    drawGraph();
  }});
  gSearchEl.addEventListener("keydown", (e) => {{
    if (e.key !== "Enter") return;
    const q = (gSearchEl.value || "").trim();
    if (!q) return;
    const hitNode = gState.nodes.find(n => matchesQuery(`${{n.label}} ${{n.subtitle || ""}}`, q));
    if (hitNode) {{ focusEgoNode(hitNode.id); return; }}
    const hitTag = trace.find(t => matchesQuery(`${{t.tag}} ${{t.meaning || ""}}`, q));
    if (hitTag) {{ focusEgoNode("tag:" + hitTag.tag); return; }}
    const hitBom = quantifiedBom.find(b => matchesQuery(`${{b.codigo}} ${{b.descricao || ""}}`, q));
    if (hitBom) {{ focusEgoNode("bom:" + hitBom.codigo); return; }}
  }});

  document.getElementById("gZoomIn").addEventListener("click", () => {{
    const st = document.getElementById("gStage");
    const cx = st.clientWidth / 2, cy = st.clientHeight / 2;
    const next = Math.min(4.0, gState.cam.scale * 1.25);
    gState.cam.x = cx - ((cx - gState.cam.x) / gState.cam.scale) * next;
    gState.cam.y = cy - ((cy - gState.cam.y) / gState.cam.scale) * next;
    gState.cam.scale = next;
    drawGraph();
  }});
  document.getElementById("gZoomOut").addEventListener("click", () => {{
    const st = document.getElementById("gStage");
    const cx = st.clientWidth / 2, cy = st.clientHeight / 2;
    const next = Math.max(0.18, gState.cam.scale * 0.8);
    gState.cam.x = cx - ((cx - gState.cam.x) / gState.cam.scale) * next;
    gState.cam.y = cy - ((cy - gState.cam.y) / gState.cam.scale) * next;
    gState.cam.scale = next;
    drawGraph();
  }});
  document.getElementById("gZoomFit").addEventListener("click", () => {{ fitGraphView(); drawGraph(); }});

  document.getElementById("gDetailPane").addEventListener("click", (e) => {{
    const egoBtn = e.target.closest("[data-gego]");
    if (egoBtn) {{ focusEgoNode(egoBtn.dataset.gego); return; }}
    const selBtn = e.target.closest("[data-gsel]");
    if (selBtn) {{
      gState.selectedId = selBtn.dataset.gsel;
      const nd = gState.nodeById.get(gState.selectedId);
      if (nd) {{
        const st = document.getElementById("gStage");
        gState.cam.x = st.clientWidth / 2 - nd.x * gState.cam.scale;
        gState.cam.y = st.clientHeight / 2 - nd.y * gState.cam.scale;
      }}
      drawGraph();
      renderGraphDetail();
      return;
    }}
    const jmp = e.target.closest("[data-gjump]");
    if (jmp) {{
      const tp = jmp.dataset.gjump;
      const gid = jmp.dataset.gid;
      if (tp === "bom7002") {{
        qSelectedCode = gid;
        const bBtn = document.querySelector('.mode-btn[data-mode="bom7002"]');
        if (bBtn) bBtn.click();
        renderQuantTable();
        renderQuantDetail(gid);
      }} else {{
        const eBtn = document.querySelector('.mode-btn[data-mode="explorer"]');
        if (eBtn) eBtn.click();
        selectNode(tp, gid);
      }}
    }}
  }});

  window.addEventListener("resize", () => {{
    if (document.getElementById("graphView").classList.contains("active")) {{
      resizeGraphCanvas();
      drawGraph();
    }}
  }});
}}

// ---- Global Local File Opener Interceptor ----
const fileUrlToLocalPath = (href) => {{
  try {{
    const u = new URL(href, location.href);
    if (u.protocol !== "file:") return "";
    const pDecoded = decodeURIComponent(u.pathname || "");
    if (u.hostname && u.hostname.toLowerCase() !== "localhost") {{
      return "\\\\\\\\" + u.hostname + pDecoded.replace(/\\//g, "\\\\");
    }}
    let p = pDecoded;
    if (/^\\/[A-Za-z]:\\//.test(p)) p = p.slice(1).replace(/\\//g, "\\\\");
    return p;
  }} catch {{
    return "";
  }}
}};
document.addEventListener("click", (e) => {{
  const link = e.target.closest("a[data-open-rel], a[data-open-path]");
  if (!link) return;
  const relPath = link.dataset.openRel || "";
  const absPath = link.dataset.openPath || "";
  const ext = (link.dataset.openExt || getExt(relPath || absPath || link.getAttribute("href"))).toLowerCase();
  if (location.protocol.startsWith("http")) {{
    if (link.dataset.openInline === "1" || ext === ".pdf") return;
    if (!relPath && !absPath) return;
    e.preventDefault();
    fetch("/api/open", {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{relPath: relPath, path: absPath}}),
    }}).then(r => r.json()).then(res => {{
      if (res && res.ok) showToast("Abrindo no aplicativo local...");
      else showToast("Erro ao abrir: " + ((res && res.error) || "arquivo não encontrado"));
    }}).catch(() => showToast("Servidor local indisponível"));
    return;
  }}
  // Direct file:// mode: PDFs open cleanly in browser tab; Office/CAD files copy dynamic local path instead of downloading
  if (ext && ext !== ".pdf") {{
    const localPath = fileUrlToLocalPath(link.getAttribute("href")) || absPath;
    if (localPath) {{
      e.preventDefault();
      if (navigator.clipboard && navigator.clipboard.writeText) {{
        navigator.clipboard.writeText(localPath).catch(() => {{}});
      }} else {{
        const ta = document.createElement("textarea");
        ta.value = localPath;
        document.body.appendChild(ta);
        ta.select();
        try {{ document.execCommand("copy"); }} catch {{}}
        document.body.removeChild(ta);
      }}
      showToast("Caminho copiado! Dica: use 'proj open' para abrir direto no Excel/AutoCAD sem download");
    }}
  }}
}});

// ---- Tubing & Mecânica (Hook-up Audit: ZH 8001/8002 vs Solo PDF vs LP 1003) ----
const hookupAudit = MODEL.hookupAudit || null;
const hookupItems = (hookupAudit && Array.isArray(hookupAudit.items)) ? hookupAudit.items : [];
const hookupByItem = new Map(hookupItems.map(x => [x.item, x]));
const hookupModeBtn = document.getElementById("hookupModeBtn");
if (hookupModeBtn && !hookupItems.length) hookupModeBtn.style.display = "none";

let hkFilter = "all";
let hkSelectedItem = null;

if (hookupAudit && hookupAudit.summary) {{
  const s = hookupAudit.summary;
  const setTxt = (id, v) => {{ const el = document.getElementById(id); if (el) el.textContent = String(v); }};
  setTxt("hkAllCount", s.totalItems || hookupItems.length);
  setTxt("hkMissCount", s.missingCount || 0);
  setTxt("hkDiffCount", s.overOrSpecCount || 0);
  setTxt("hkOkCount", s.okCount || 0);
}}

function getFilteredHookupRows() {{
  const q = (document.getElementById("hkSearch") && document.getElementById("hkSearch").value) || "";
  return hookupItems.filter(it => {{
    if (hkFilter === "FALTANDO" && it.status !== "FALTANDO") return false;
    if (hkFilter === "DIFF" && !["A_MAIS", "FORA_SPEC", "ERRO_ZH"].includes(it.status)) return false;
    if (hkFilter === "OK" && it.status !== "OK") return false;
    if (hkFilter === "O2" && !it.o2Clean) return false;
    if (q && !matchesQuery(`${{it.item}} ${{it.lote}} ${{it.code}} ${{it.desc}} ${{it.origin || ""}} ${{it.destination || ""}} ${{it.reason || ""}} ${{it.lpItem}} ${{it.status}} ${{it.note}}`, q)) return false;
    return true;
  }});
}}

function hkStatusLabel(st) {{
  const map = {{
    OK: "OK",
    FALTANDO: "FALTANDO SOLO",
    A_MAIS: "A MAIS SOLO",
    FORA_SPEC: "FORA SPEC",
    ERRO_ZH: "ERRO ZH",
    LINDE: "FORN. LINDE",
  }};
  return map[st] || st;
}}

function renderHookupTable() {{
  const wrap = document.getElementById("hkTableWrap");
  if (!wrap) return;
  const rows = getFilteredHookupRows();
  if (!rows.length) {{
    wrap.innerHTML = '<div class="empty">Nenhum item encontrado para o filtro atual.</div>';
    return;
  }}
  const fmtN = (v) => Number(v || 0).toLocaleString("pt-BR", {{ maximumFractionDigits: 2 }});
  const trs = rows.map(it => {{
    const sel = it.item === hkSelectedItem ? "selected" : "";
    const dCls = it.delta < 0 ? "color:#dc2626" : (it.delta > 0 ? "color:#ea580c" : "color:#16a34a");
    const dStr = it.delta === 0 ? "0" : (it.delta > 0 ? `+${{fmtN(it.delta)}}` : fmtN(it.delta));
    return `<tr class="${{sel}}" data-hk-item="${{it.item}}">
      <td class="num">${{it.item}}</td>
      <td><span class="muted" style="font-size:11px">${{esc(it.lote)}}</span></td>
      <td><code>${{esc(it.code)}}</code></td>
      <td title="${{esc(it.desc)}}">${{esc(it.desc)}}</td>
      <td>${{esc(it.unit)}}</td>
      <td class="num">${{fmtN(it.qtdSolo)}}</td>
      <td class="num muted">${{fmtN(it.qtdLp1003)}}</td>
      <td class="num">${{fmtN(it.qtdZh)}}</td>
      <td class="num" style="${{dCls}}">${{dStr}}</td>
      <td class="num"><strong>${{fmtN(it.qtdCompra)}}</strong></td>
      <td><span class="badge b-${{esc(it.status)}}">${{esc(hkStatusLabel(it.status))}}</span></td>
    </tr>`;
  }}).join("");
  wrap.innerHTML = `<table class="q-table" style="min-width:1040px">
    <thead><tr>
      <th style="width:42px">#</th>
      <th style="width:145px">Lote</th>
      <th style="width:165px">Código Ref.</th>
      <th>Descrição Técnica</th>
      <th style="width:40px">Un</th>
      <th style="width:74px" class="num">Solo PDF</th>
      <th style="width:68px" class="num">LP 1003</th>
      <th style="width:72px" class="num">Projeto ZH</th>
      <th style="width:72px" class="num">Δ (S−ZH)</th>
      <th style="width:76px" class="num">Compra</th>
      <th style="width:112px">Status</th>
    </tr></thead>
    <tbody>${{trs}}</tbody>
  </table>`;
}}

function renderHookupDetail(itemNum) {{
  const it = hookupByItem.get(Number(itemNum));
  const titleEl = document.getElementById("hkDetailTitle");
  const pane = document.getElementById("hkDetailPane");
  if (!pane) return;
  if (!it) {{
    if (titleEl) titleEl.textContent = "Inspetor Tubing & Mecânica";
    pane.innerHTML = '<div class="empty">Selecione um item da tabela.</div>';
    return;
  }}
  if (titleEl) titleEl.textContent = `Item #${{it.item}} · ${{it.code}}`;
  const fmtN = (v) => Number(v || 0).toLocaleString("pt-BR", {{ maximumFractionDigits: 2 }});
  const dStr = it.delta === 0 ? "0" : (it.delta > 0 ? `+${{fmtN(it.delta)}}` : fmtN(it.delta));
  const o2Badge = it.o2Clean
    ? '<span class="badge b-FALTANDO">LIMPEZA O2 (ASTM G93 / LS 034-60X)</span>'
    : '<span class="badge b-LINDE">SEM LIMPEZA O2</span>';
  const areasHtml = Object.entries(it.areas || {{}}).map(([k, v]) =>
    `<span class="chip"><strong>${{esc(k)}}</strong>: ${{fmtN(v)}} ${{esc(it.unit)}}</span>`
  ).join("");
  const zhHtml = (it.zhRefs || []).map(r => `
    <div class="ev-item">
      <div class="ev-head">
        <div><strong>${{esc(r.shortDoc)}} · p.${{r.page}}</strong> <span class="muted">(Item #${{r.bomItem}})</span></div>
        <button type="button" class="btn-link" data-hk-goto2d="${{esc(r.relPath)}}" data-hk-page="${{r.page}}" data-hk-tag="${{esc(it.spotTag)}}">🗺️ Ver no 2D (p.${{r.page}})</button>
      </div>
      <div class="ev-snip">Parcial: <strong>${{esc(r.parcial)}}</strong> · Geral: <strong>${{esc(r.geral)}}</strong>${{r.tags && r.tags.length ? ` · TAGs: <code>${{esc(r.tags.slice(0, 6).join(", "))}}</code>` : ""}}</div>
    </div>`).join("");
  const soloHtml = (it.soloRefs || []).map(s => `
    <div class="ev-item">
      <div class="ev-head">
        <div><strong>PDF Solo · Item #${{s.itemNo}}</strong> <span class="muted">(p.${{s.page}})</span></div>
        <button type="button" class="btn-link" data-hk-goto2d="${{esc(s.relPath)}}" data-hk-page="${{s.page}}" data-hk-tag="${{esc(it.spotTag)}}">🗺️ Ver Cotação 2D (p.${{s.page}})</button>
      </div>
      <div class="ev-snip"><code>${{esc(s.codeRaw)}}</code> · Qtd cotada: <strong>${{fmtN(s.qty)}} ${{esc(it.unit)}}</strong></div>
    </div>`).join("");
  pane.innerHTML = `
    <div class="card">
      <h2><span>#${{it.item}} · ${{esc(it.code)}}</span><span class="badge b-${{esc(it.status)}}">${{esc(hkStatusLabel(it.status))}}</span></h2>
      <div style="margin:6px 0">${{o2Badge}} <span class="pill-meta">${{esc(it.lote)}}</span> <span class="pill-meta">LP 1003: ${{esc(it.lpItem)}}</span></div>
      <div style="font-size:12.5px;margin-top:6px">${{esc(it.desc)}}</div>
      <div class="flow" style="margin-top:10px;grid-template-columns:repeat(4,1fr)">
        <div class="flow-box"><div class="fl-lbl">PDF Solo</div><div style="font-size:15px;font-weight:700">${{fmtN(it.qtdSolo)}} ${{esc(it.unit)}}</div></div>
        <div class="flow-box"><div class="fl-lbl">LP 1003</div><div style="font-size:15px;font-weight:700;color:#64748b">${{fmtN(it.qtdLp1003)}} ${{esc(it.unit)}}</div></div>
        <div class="flow-box"><div class="fl-lbl">Projeto ZH</div><div style="font-size:15px;font-weight:700">${{fmtN(it.qtdZh)}} ${{esc(it.unit)}}</div></div>
        <div class="flow-box"><div class="fl-lbl">Compra Rec.</div><div style="font-size:15px;font-weight:700;color:#1d4ed8">${{fmtN(it.qtdCompra)}} ${{esc(it.unit)}}</div></div>
      </div>
      <div style="margin-top:8px;padding:8px;border-radius:6px;background:#fefce8;border:1px solid #fde047;color:#713f12;font-size:12px">
        <strong>Δ (Solo − ZH) = ${{dStr}} ${{esc(it.unit)}}</strong> · ${{esc(it.note)}}
      </div>
    </div>
    ${{(it.origin || it.destination || it.reason) ? `<div class="card" style="background:#f8fafc;border-color:#bfdbfe">
      <h3 style="color:#1e3a8a">Origem, Aplicação &amp; Justificativa</h3>
      ${{it.origin ? `<div style="font-size:12px;margin-bottom:6px;line-height:1.4"><strong>De onde veio:</strong> ${{esc(it.origin)}}</div>` : ""}}
      ${{it.destination ? `<div style="font-size:12px;margin-bottom:6px;line-height:1.4"><strong>Para onde vai:</strong> ${{esc(it.destination)}}</div>` : ""}}
      ${{it.reason ? `<div style="font-size:12px;line-height:1.4"><strong>Por que foi listado / Base Qtd:</strong> ${{esc(it.reason)}}</div>` : ""}}
    </div>` : ""}}
    ${{areasHtml ? `<div class="card"><h3>Rateio por Área (LP 1003)</h3><div>${{areasHtml}}</div></div>` : ""}}
    <div class="card">
      <h3>Desenhos Típicos ZH 8001 / ZH 8002 (${{(it.zhRefs || []).length}})</h3>
      ${{zhHtml || '<div class="muted">Sem linha direta na tabela BOM de ZH 8001/8002 — ver quadro "Origem, Aplicação &amp; Justificativa" acima.</div>'}}
    </div>
    <div class="card">
      <h3>Cotação Terceiros — PDF Solo (${{(it.soloRefs || []).length}})</h3>
      ${{soloHtml || '<div class="muted" style="color:#dc2626">Ausente na cotação Solo Engenharia (0 cotado).</div>'}}
    </div>`;
}}

document.querySelectorAll(".q-pill[data-hkfilter]").forEach(btn => {{
  btn.addEventListener("click", () => {{
    hkFilter = btn.dataset.hkfilter || "all";
    document.querySelectorAll(".q-pill[data-hkfilter]").forEach(b => b.classList.toggle("active", b === btn));
    renderHookupTable();
  }});
}});
const hkSearchEl = document.getElementById("hkSearch");
if (hkSearchEl) hkSearchEl.addEventListener("input", renderHookupTable);
const hkWrapEl = document.getElementById("hkTableWrap");
if (hkWrapEl) {{
  hkWrapEl.addEventListener("click", (e) => {{
    const tr = e.target.closest("tr[data-hk-item]");
    if (!tr) return;
    hkSelectedItem = Number(tr.dataset.hkItem);
    renderHookupTable();
    renderHookupDetail(hkSelectedItem);
  }});
}}
const hkDetailEl = document.getElementById("hkDetailPane");
if (hkDetailEl) {{
  hkDetailEl.addEventListener("click", (e) => {{
    const btn = e.target.closest("[data-hk-goto2d]");
    if (!btn) return;
    p2dState.selectedKind = "hookup";
    openInPlan2d(btn.dataset.hkGoto2d, Number(btn.dataset.hkPage || 1), btn.dataset.hkTag || "");
  }});
}}
const exportHkBtn = document.getElementById("exportHkBtn");
if (exportHkBtn) {{
  exportHkBtn.addEventListener("click", () => {{
    const cols = ["Item", "Lote", "Item LP 1003", "Código Ref.", "Descrição Técnica", "De Onde Veio (Origem)", "Para Onde Vai (Aplicação)", "Por Que Foi Listado / Base Qtd", "Limpeza O2", "Un", "Qtd PDF Solo", "Qtd LP 1003", "Qtd Projeto ZH", "Delta (Solo-ZH)", "Qtd Compra", "Status", "Observação"];
    const rows = getFilteredHookupRows().map(it => [
      it.item, it.lote, it.lpItem, it.code, it.desc, it.origin || "", it.destination || "", it.reason || "", it.o2Clean ? "SIM" : "NÃO", it.unit,
      it.qtdSolo, it.qtdLp1003, it.qtdZh, it.delta, it.qtdCompra, hkStatusLabel(it.status), it.note
    ]);
    const blob = buildStyledXlsx("Tubing_Mecanica", cols, rows);
    downloadBlob(blob, `tubing_mecanica_auditoria_${{(meta.scope || "all").replace(/[^A-Za-z0-9_-]+/g, "_")}}.xlsx`);
  }});
}}

// ---- Interactive 2D Navigable Plan Viewer (Mini-Navisworks 2D) ----
const p2dAreas = [
  ...areas.filter(a => Array.isArray(a.interactivePages) && a.interactivePages.length > 0),
  ...((hookupAudit && Array.isArray(hookupAudit.p2dAreas)) ? hookupAudit.p2dAreas : []).filter(a => Array.isArray(a.interactivePages) && a.interactivePages.length > 0),
];
const p2dState = {{
  inited: false,
  areaRel: null,
  pageIdx: 0,
  selectedTag: null,
  selectedKind: "inst",
  selectedSpotIdx: -1,
  filter: "all",
  search: "",
  showBoxes: true,
  showCables: true,
  showSections: true,
  sectionBack: null,
  tx: 0,
  ty: 0,
  scale: 1,
  panning: false,
  dragDist: 0,
  lastPtr: {{ x: 0, y: 0 }},
}};

function findTagInPlan2d(tag) {{
  for (const a of p2dAreas) {{
    for (const pg of a.interactivePages) {{
      if ((pg.hotspots || []).some(h => h.tag === tag)) {{
        return {{ areaRel: a.rel_path, page: pg.page }};
      }}
    }}
  }}
  return null;
}}

function _curPlanArea() {{
  return p2dAreas.find(a => a.rel_path === p2dState.areaRel) || p2dAreas[0] || null;
}}
function _curPlanPage() {{
  const a = _curPlanArea();
  if (!a || !a.interactivePages || !a.interactivePages.length) return null;
  return a.interactivePages[p2dState.pageIdx] || a.interactivePages[0];
}}

function applyPlanTransform() {{
  const st = document.getElementById("p2dStage");
  if (!st) return;
  st.style.transform = `translate(${{p2dState.tx}}px, ${{p2dState.ty}}px) scale(${{p2dState.scale}})`;
  const pct = document.getElementById("p2dZoomPct");
  if (pct) pct.textContent = Math.round(p2dState.scale * 100) + "%";
}}

function fitPlanView() {{
  const vp = document.getElementById("p2dViewport");
  const img = document.getElementById("p2dImg");
  if (!vp || !img || !img.naturalWidth || !img.naturalHeight) return;
  const vw = Math.max(300, vp.clientWidth - 24);
  const vh = Math.max(260, vp.clientHeight - 24);
  const sc = Math.max(0.2, Math.min(2.0, Math.min(vw / img.naturalWidth, vh / img.naturalHeight)));
  p2dState.scale = sc;
  p2dState.tx = Math.round((vp.clientWidth - img.naturalWidth * sc) / 2);
  p2dState.ty = Math.round((vp.clientHeight - img.naturalHeight * sc) / 2);
  applyPlanTransform();
}}

function focusPlanSpot(spot, zoomLevel = 2.0) {{
  const vp = document.getElementById("p2dViewport");
  const img = document.getElementById("p2dImg");
  if (!vp || !img || !img.naturalWidth || !spot || !spot.normBbox) return;
  const [nx0, ny0, nx1, ny1] = spot.normBbox;
  const cx = ((nx0 + nx1) / 2) * img.naturalWidth;
  const cy = ((ny0 + ny1) / 2) * img.naturalHeight;
  const fitScale = Math.min(vp.clientWidth / img.naturalWidth, vp.clientHeight / img.naturalHeight);
  p2dState.scale = Math.max(0.35, Math.min(6.0, Math.max(p2dState.scale, fitScale * zoomLevel)));
  p2dState.tx = Math.round(vp.clientWidth / 2 - cx * p2dState.scale);
  p2dState.ty = Math.round(vp.clientHeight / 2 - cy * p2dState.scale);
  applyPlanTransform();
}}

function renderPlanHotspots() {{
  const box = document.getElementById("p2dHotspots");
  const stEl = document.getElementById("p2dStats");
  const pg = _curPlanPage();
  if (!box) return;
  box.classList.toggle("hide-boxes", !p2dState.showBoxes);
  if (!pg) {{
    box.innerHTML = "";
    if (stEl) stEl.textContent = "Sem plantas 2D interativas (execute com --with-crops)";
    return;
  }}
  const q = p2dState.search.trim();
  const spots = pg.hotspots || [];
  let visible = 0;
  let html = "";
  spots.forEach((h, idx) => {{
    const isCable = h.kind === "cable" || h.status === "CABLE";
    const isOrphanCable = h.kind === "orphan_cable" || h.status === "ORPHAN_CABLE";
    const isSection = h.kind === "section" || h.kind === "keyplan" || h.status === "SECTION";
    if (isSection && !p2dState.showSections && p2dState.filter !== "SECTION") return;
    if ((isCable || isOrphanCable) && !p2dState.showCables && p2dState.filter !== "CABLE" && p2dState.filter !== "orphan") return;
    if (p2dState.filter === "SECTION" && !isSection) return;
    if (p2dState.filter === "CABLE" && !(isCable || isOrphanCable)) return;
    if (p2dState.filter === "OK" && (isCable || isOrphanCable || isSection || h.status !== "OK")) return;
    if (p2dState.filter === "orphan" && !(isOrphanCable || (!isCable && !isSection && h.status !== "OK"))) return;
    visible++;
    const [nx0, ny0, nx1, ny1] = h.normBbox;
    let xPct = nx0 * 100;
    let wPct = Math.max(0, (nx1 - nx0) * 100);
    if (wPct < 0.2) {{
      const padX = (0.2 - wPct) / 2;
      xPct = Math.max(0, xPct - padX);
      wPct = 0.2;
    }}
    const yPct = ny0 * 100;
    const hPct = Math.max(0, (ny1 - ny0) * 100);
    const isSel = (p2dState.selectedTag === h.tag) && (p2dState.selectedSpotIdx === idx || p2dState.selectedSpotIdx < 0);
    const isMatch = q && matchesQuery(`${{h.tag}} ${{h.meaning || ""}}`, q);
    const extraCls = isCable ? " spot-CABLE" : (isOrphanCable ? " spot-ORPHAN_CABLE" : (isSection ? " spot-SECTION" : ""));
    const cls = `p2d-spot st-${{esc(h.status || "OK")}}${{extraCls}}${{isSel ? " selected" : ""}}${{isMatch ? " match" : ""}}`;
    const lbl = isSel ? `<span class="p2d-label">${{esc(h.tag)}}</span>` : "";
    const kindStr = h.kind || (isCable ? "cable" : (isOrphanCable ? "orphan_cable" : (isSection ? "section" : "inst")));
    html += `<div class="${{cls}}" data-p2d-idx="${{idx}}" data-p2d-tag="${{esc(h.tag)}}" data-p2d-kind="${{esc(kindStr)}}" title="${{esc(h.tag + (h.meaning ? ' · ' + h.meaning : ''))}}" style="left:${{xPct}}%;top:${{yPct}}%;width:${{wPct}}%;height:${{hPct}}%">${{lbl}}</div>`;
  }});
  box.innerHTML = html;
  if (stEl) stEl.textContent = `${{visible}} / ${{spots.length}} TAGs clicáveis nesta folha`;
}}

function renderPlanDetail() {{
  const titleEl = document.getElementById("p2dDetailTitle");
  const pane = document.getElementById("p2dDetailPane");
  if (!pane) return;
  const a = _curPlanArea();
  const pg = _curPlanPage();
  if (!a || !pg) {{
    if (titleEl) titleEl.textContent = "Inspetor da Planta 2D";
    pane.innerHTML = '<div class="empty">Nenhuma planta 2D interativa disponível. Execute com <code>--with-crops</code>.</div>';
    return;
  }}

  if (p2dState.selectedTag) {{
    const spot = (pg.hotspots || []).find((h, i) => h.tag === p2dState.selectedTag && (p2dState.selectedSpotIdx < 0 || i === p2dState.selectedSpotIdx))
      || (pg.hotspots || []).find(h => h.tag === p2dState.selectedTag);
    const isHookupSel = (p2dState.selectedKind === "hookup" || (spot && spot.kind === "hookup"));
    if (isHookupSel && spot && spot.hookupItem && hookupByItem.has(Number(spot.hookupItem))) {{
      const it = hookupByItem.get(Number(spot.hookupItem));
      const fmtN = (v) => Number(v || 0).toLocaleString("pt-BR", {{ maximumFractionDigits: 2 }});
      const dStr = it.delta === 0 ? "0" : (it.delta > 0 ? `+${{fmtN(it.delta)}}` : fmtN(it.delta));
      if (titleEl) titleEl.textContent = `Tubing / Hook-up · #${{it.item}} ${{it.code}}`;
      const pdfHref = pdfPageUrl(a.rel_path, a.fileUri, pg.page, (spot && spot.bbox) || "");
      const zhChips = (it.zhRefs || []).map(r =>
        `<button type="button" class="chip" data-p2d-goto-area="${{esc(r.relPath)}}" data-p2d-goto-page="${{r.page}}" data-p2d-goto-tag="${{esc(it.spotTag)}}" data-p2d-goto-kind="hookup">📐 <strong>${{esc(r.shortDoc)}} p.${{r.page}}</strong> <span class="muted">${{esc(r.geral)}}</span></button>`
      ).join("");
      const soloChips = (it.soloRefs || []).map(s =>
        `<button type="button" class="chip" data-p2d-goto-area="${{esc(s.relPath)}}" data-p2d-goto-page="${{s.page}}" data-p2d-goto-tag="${{esc(it.spotTag)}}" data-p2d-goto-kind="hookup">🧾 <strong>Solo #${{s.itemNo}} p.${{s.page}}</strong> <span class="muted">${{fmtN(s.qty)}} ${{esc(it.unit)}}</span></button>`
      ).join("");
      pane.innerHTML = `
        <div class="card">
          <h2><span>#${{it.item}} · ${{esc(it.code)}}</span><span class="badge b-${{esc(it.status)}}">${{esc(hkStatusLabel(it.status))}}</span></h2>
          <div style="font-size:12px;margin-top:4px">${{esc(it.desc)}}</div>
          <div class="flow" style="margin-top:9px;grid-template-columns:repeat(4,1fr)">
            <div class="flow-box"><div class="fl-lbl">Solo PDF</div><strong>${{fmtN(it.qtdSolo)}}</strong></div>
            <div class="flow-box"><div class="fl-lbl">LP 1003</div><strong>${{fmtN(it.qtdLp1003)}}</strong></div>
            <div class="flow-box"><div class="fl-lbl">Projeto ZH</div><strong>${{fmtN(it.qtdZh)}}</strong></div>
            <div class="flow-box"><div class="fl-lbl">Compra</div><strong style="color:#1d4ed8">${{fmtN(it.qtdCompra)}}</strong></div>
          </div>
          <div style="margin-top:8px;padding:7px;border-radius:6px;background:#fefce8;border:1px solid #fde047;color:#713f12;font-size:11.5px"><strong>Δ (Solo − ZH) = ${{dStr}} ${{esc(it.unit)}}</strong> · ${{esc(it.note)}}</div>
          <div style="margin-top:9px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            ${{pdfHref ? `<a class="btn-link" href="${{esc(pdfHref)}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(pg.page)}})</a>` : ""}}
            <button type="button" class="crumb-back" data-p2d-jump="hookup" data-p2d-id="${{it.item}}">🔧 Ver na Tabela Tubing</button>
            <button type="button" class="crumb-back" data-p2d-clear="1">← Folha</button>
          </div>
        </div>
        ${{zhChips ? `<div class="card"><h3>Típicos ZH (${{(it.zhRefs || []).length}})</h3><div>${{zhChips}}</div></div>` : ""}}
        ${{soloChips ? `<div class="card"><h3>Cotação Solo (${{(it.soloRefs || []).length}})</h3><div>${{soloChips}}</div></div>` : '<div class="card"><h3>Cotação Solo</h3><div class="muted" style="color:#dc2626">Item ausente na cotação Solo Engenharia.</div></div>'}}`;
      return;
    }}
    const isSectionSel = (p2dState.selectedKind === "section" || (spot && spot.kind === "section"));
    if (isSectionSel) {{
      const back = p2dState.sectionBack;
      const backPage = (back && back.fromPage) || (spot && spot.targetPage) || pg.page;
      const isSamePage = backPage === pg.page;
      const backLabel = isSamePage ? "◀ Voltar ao corte" : `◀ Voltar para p.${{backPage}}`;
      if (titleEl) titleEl.textContent = `Corte / Vista · ${{p2dState.selectedTag}} (p.${{pg.page}})`;
      const pdfHref = pdfPageUrl(a.rel_path, a.fileUri, pg.page, (spot && spot.bbox) || "");
      pane.innerHTML = `
        <div class="card">
          <h2><span>${{esc(p2dState.selectedTag)}}</span><span class="badge b-SECTION">CORTE / VISTA</span></h2>
          <div class="muted">${{esc(a.doc_code)}} · Folha p.${{esc(pg.page)}}</div>
          <div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            ${{pdfHref ? `<a class="btn-link" href="${{esc(pdfHref)}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(pg.page)}})</a>` : ""}}
            <button type="button" class="crumb-back" data-p2d-sec-back="${{esc(backPage)}}">${{esc(backLabel)}}</button>
            <button type="button" class="crumb-back" data-p2d-clear="1">Visão da Folha</button>
          </div>
        </div>`;
      return;
    }}
    const isOrphanCableSel = (p2dState.selectedKind === "orphan_cable" || (spot && spot.kind === "orphan_cable"));
    if (isOrphanCableSel) {{
      const oTag = p2dState.selectedTag;
      if (titleEl) titleEl.textContent = `Circuito Órfão · ${{oTag}}`;
      const pdfHref = pdfPageUrl(a.rel_path, a.fileUri, pg.page, (spot && spot.bbox) || "");
      const sheetHits = [];
      const seenSh = new Set();
      p2dAreas.forEach(ar => (ar.interactivePages || []).forEach(ip => {{
        if ((ip.hotspots || []).some(h => h.tag === oTag)) {{
          const k = `${{ar.rel_path}}::${{ip.page}}`;
          if (!seenSh.has(k)) {{ seenSh.add(k); sheetHits.push({{ area: ar, page: ip.page }}); }}
        }}
      }}));
      pane.innerHTML = `
        <div class="card">
          <h2><span>${{esc(oTag)}}</span><span class="badge b-ORPHAN_CABLE">SEM LC (ÓRFÃO)</span></h2>
          <div style="margin-top:6px;padding:8px;border-radius:6px;background:#fef3c7;border:1px solid #f59e0b;color:#92400e;font-size:12.5px">Encontrado na planta 2D, porém sem ocorrência nas Listas de Cabos (<code>.xlsx</code>) indexadas.</div>
          <div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            ${{pdfHref ? `<a class="btn-link" href="${{esc(pdfHref)}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(pg.page)}})</a>` : ""}}
            <button type="button" class="crumb-back" data-p2d-clear="1">← Planta</button>
          </div>
        </div>
        <div class="card">
          <h3>Plantas onde aparece (${{sheetHits.length}})</h3>
          <div>${{sheetHits.map(sh =>
            `<button type="button" class="chip" data-p2d-goto-area="${{esc(sh.area.rel_path)}}" data-p2d-goto-page="${{esc(sh.page)}}" data-p2d-goto-tag="${{esc(oTag)}}" data-p2d-goto-kind="orphan_cable">🗺️ <strong>${{esc(sh.area.doc_code)}}</strong> <span class="muted">p.${{esc(sh.page)}}</span></button>`
          ).join("")}}</div>
        </div>`;
      return;
    }}
    const isCableSel = (p2dState.selectedKind === "cable" || (spot && spot.kind === "cable") || (!traceByTag.has(p2dState.selectedTag) && cableByTag.has(p2dState.selectedTag)));
    if (isCableSel && cableByTag.has(p2dState.selectedTag)) {{
      const ct = cableByTag.get(p2dState.selectedTag);
      if (titleEl) titleEl.textContent = `Cabo / Circuito · ${{ct.tag}}`;
      const pdfHref = pdfPageUrl(a.rel_path, a.fileUri, pg.page, (spot && spot.bbox) || "");
      const metersBadge = ct.totalMeters > 0 ? `<span class="badge b-OK">${{Number(ct.totalMeters).toLocaleString("pt-BR", {{maximumFractionDigits: 2}})}} m</span>` : "";
      const codeChips = (ct.cableCodes || []).map(cd =>
        `<button type="button" class="chip" data-p2d-jump="bom7002" data-p2d-id="${{esc(cd)}}"><span class="dot dot-CABLE"></span><code>${{esc(cd)}}</code></button>`
      ).join("");
      const lcItems = (ct.cableLists || []).map(lc => `
        <div class="ev-item">
          <div class="ev-head">
            <div><strong>${{esc(lc.doc_code)}}</strong> · <span class="muted">${{esc(lc.location)}}</span></div>
            ${{openBtn(lc.rel_path, lc.fileUri, resolveAbsPath(lc), "Abrir original")}}
          </div>
          <div class="ev-snip">${{lc.cableCode ? `<code>${{esc(lc.cableCode)}}</code> ` : ""}}${{lc.qty > 0 ? `<strong>${{Number(lc.qty).toLocaleString("pt-BR", {{maximumFractionDigits: 2}})}} ${{esc(lc.unit || "m")}}</strong> · ` : ""}}${{esc(lc.detail || "(sem descrição de origem/função)")}}</div>
        </div>`).join("");
      const seenSheet = new Set();
      const sheetChips = (ct.evidences || []).filter(ev => {{
        const k = `${{ev.rel_path}}::${{ev.page}}`;
        if (seenSheet.has(k)) return false;
        seenSheet.add(k);
        return true;
      }}).map(ev =>
        `<button type="button" class="chip" data-p2d-goto-area="${{esc(ev.rel_path)}}" data-p2d-goto-page="${{esc(ev.page || 1)}}" data-p2d-goto-tag="${{esc(ct.tag)}}">🗺️ <strong>${{esc(ev.doc_code)}}</strong> <span class="muted">p.${{esc(ev.page || 1)}}</span></button>`
      ).join("");
      pane.innerHTML = `
        <div class="card">
          <h2><span>${{esc(ct.tag)}}</span><span class="badge b-CABLE">CABO / CIRCUITO</span>${{metersBadge}}</h2>
          ${{codeChips ? `<div style="margin-top:6px">${{codeChips}}</div>` : ""}}
          <div style="margin-top:9px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            ${{pdfHref ? `<a class="btn-link" href="${{esc(pdfHref)}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(pg.page)}})</a>` : ""}}
            <button type="button" class="crumb-back" data-p2d-clear="1">← Planta</button>
          </div>
        </div>
        <div class="card">
          <h3>Listas de Cabos (${{(ct.cableLists || []).length}})</h3>
          ${{lcItems || '<div class="muted">Sem entradas de LC.</div>'}}
        </div>
        <div class="card">
          <h3>Plantas onde este circuito passa (${{(ct.areas || []).length}})</h3>
          <div>${{sheetChips || '<span class="muted">—</span>'}}</div>
        </div>`;
      return;
    }}
    const t = traceByTag.get(p2dState.selectedTag);
    if (!t) {{ p2dState.selectedTag = null; renderPlanDetail(); return; }}
    if (titleEl) titleEl.textContent = `Planta 2D · ${{t.tag}}`;

    const pdfHref = pdfPageUrl(a.rel_path, a.fileUri, pg.page, (spot && spot.bbox) || "");
    const overlapBadge = (t.overlapLayouts && t.overlapLayouts.length > 1)
      ? `<span class="badge b-MEDIUM">Sobreposição: ${{t.overlapLayouts.length}} plantas</span>` : "";
    const flowCard = (lbl, items) => `<div class="flow-box"><div class="fl-lbl">${{lbl}}</div><div>${{items && items.length ? items.map(x => `<code>${{esc(x)}}</code>`).join("<br>") : '<span class="muted">—</span>'}}</div></div>`;
    const evs = t.evidences || [];
    const tagDocSet = new Set([...(t.areas || []), ...(t.cableLists || []), ...(t.typicals || [])]);
    const relBom = quantifiedBom.filter(q => (q.totalQty > 0) && (q.sources || []).some(s => tagDocSet.has(s.doc_code))).slice(0, 15);
    const crops = evs.filter(e => e.cropRelPath);

    pane.innerHTML = `
      <div class="card">
        <h2><span>${{esc(t.tag)}}</span><span class="badge b-${{esc(t.status)}}">${{esc(t.status)}}</span>${{overlapBadge}}</h2>
        <div><strong>${{esc(t.meaning)}}</strong> · ${{t.docCount}} documento(s) único(s)</div>
        <div style="margin-top:9px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          ${{pdfHref ? `<a class="btn-link" href="${{esc(pdfHref)}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(pg.page)}})</a>` : ""}}
          <button type="button" class="crumb-back" data-p2d-jump="explorer" data-p2d-id="${{esc(t.tag)}}">Ver no Explorador</button>
          <button type="button" class="crumb-back" data-p2d-jump="graph" data-p2d-id="${{esc("tag:" + t.tag)}}">Ver no Grafo</button>
          <button type="button" class="crumb-back" data-p2d-clear="1">← Planta</button>
        </div>
        <div class="flow" style="margin-top:10px">
          ${{flowCard("Planta / Área", t.areas)}}
          ${{flowCard("Lista de Cabos", t.cableLists)}}
          ${{flowCard("Típicos", t.typicals)}}
          ${{flowCard("Outros Docs", t.otherDocs)}}
        </div>
      </div>
      ${{renderSensorDossierHtml(t.tag)}}
      <div class="card">
        <h3>Documentação &amp; Evidências (${{evs.length}})</h3>
        ${{evs.length ? evs.map(ev => {{
          const isPdf = getExt(ev.rel_path || ev.fileUri) === ".pdf";
          const evBtn = isPdf
            ? `<a class="btn-link" href="${{esc(pdfPageUrl(ev.rel_path, ev.fileUri, ev.page || 1, ev.bbox || ""))}}" target="_blank" data-open-inline="1">Abrir PDF (p.${{esc(ev.page || 1)}})</a>`
            : openBtn(ev.rel_path, ev.fileUri, resolveAbsPath(ev), "Abrir original");
          return `<div class="ev-item"><div class="ev-head"><div><strong>${{esc(ev.doc_code || ev.rel_path)}}</strong> · <span class="muted">${{esc(ev.location)}}</span></div>${{evBtn}}</div><div class="ev-snip">${{esc(ev.snippet || "(sem trecho)")}}</div></div>`;
        }}).join("") : '<div class="muted">Sem evidências indexadas.</div>'}}
      </div>
      ${{relBom.length ? `<div class="card"><h3>Materiais / BOM 7002 (${{relBom.length}})</h3><div>${{relBom.map(q =>
        `<button type="button" class="chip" data-p2d-jump="bom7002" data-p2d-id="${{esc(q.codigo)}}"><span class="dot ${{q.inMemorial ? 'dot-OK' : 'dot-HIGH'}}"></span><strong>${{esc(q.codigo)}}</strong> <span class="muted">${{esc(q.totalQty)}} ${{esc(q.unit)}}</span></button>`
      ).join("")}}</div></div>` : ""}}
      ${{crops.length ? `<div class="card"><h3>Recortes Visuais (${{crops.length}})</h3><div class="gallery-grid">${{crops.slice(0, 6).map(e => {{
        const cpg = e.page || 1;
        const chref = pdfPageUrl(e.rel_path, e.fileUri, cpg, e.bbox || "");
        const nb = Array.isArray(e.normBbox) ? e.normBbox.join(",") : "";
        return `<div class="thumb-card" data-crop="${{esc(e.cropRelPath)}}" data-cap="${{esc((e.doc_code || e.rel_path) + ' · p.' + cpg)}}" data-pdf-href="${{esc(chref)}}" data-pdf-page="${{esc(cpg)}}" data-page-img="${{esc(e.pageRelPath || "")}}" data-norm-bbox="${{esc(nb)}}" data-bbox="${{esc(e.bbox || "")}}">
          <img src="${{esc(e.cropRelPath)}}" loading="lazy" alt="${{esc(t.tag)}}">
          <div class="thumb-cap"><span>${{esc(e.doc_code || e.rel_path)}} · p.${{esc(cpg)}}</span></div>
        </div>`;
      }}).join("")}}</div></div>` : ""}}`;
    return;
  }}

  // Area overview
  if (titleEl) titleEl.textContent = `Planta 2D · ${{a.doc_code}} (p.${{pg.page}})`;
  const citedMissing = missingRefs.filter(r => (r.citedIn || []).includes(a.rel_path));
  const spots = pg.hotspots || [];
  const fbBanner = a.annotFallbackRev
    ? `<div style="margin-top:6px;padding:6px 8px;border-radius:6px;background:#eff6ff;border:1px solid #93c5fd;color:#1e40af;font-size:11.5px">ℹ️ Hotspots herdados da Rev. ${{esc(a.annotFallbackRev)}} (Rev. atual plotada sem texto SHX)</div>`
    : "";
  pane.innerHTML = `
    <div class="card">
      <h2><span>${{esc(a.doc_code)}}</span>${{openBtn(a.rel_path, a.fileUri, resolveAbsPath(a), "Abrir PDF da Planta", "btn-link", pg.page, true)}}</h2>
      <div><strong>${{esc(a.doc_title)}}</strong></div>
      <div class="muted" style="margin-top:4px">Folha p.${{esc(pg.page)}} · ${{spots.length}} TAG(s) clicáveis</div>
      ${{fbBanner}}
    </div>
    ${{citedMissing.length ? `<div class="card"><h3>Documentos Faltantes Citados (${{citedMissing.length}})</h3><div>${{citedMissing.map(r =>
      `<button type="button" class="chip" data-p2d-jump="missing" data-p2d-id="${{esc(r.docRef)}}"><span class="dot dot-CRITICAL"></span>${{esc(r.docRef)}}</button>`
    ).join("")}}</div></div>` : ""}}
    <div class="card">
      <h3>TAGs nesta Folha (${{spots.length}})</h3>
      <div>${{spots.length ? spots.map((h, idx) =>
        `<button type="button" class="chip" data-p2d-pick="${{idx}}" data-p2d-tag="${{esc(h.tag)}}"><span class="dot dot-${{esc(h.status)}}"></span><strong>${{esc(h.tag)}}</strong> <span class="muted">${{esc((h.meaning || "").slice(0, 20))}}</span></button>`
      ).join("") : '<span class="muted">Nenhum TAG com bbox nesta folha.</span>'}}</div>
    </div>`;
}}

const p2dOpenKeys = new Set();

function renderPlanTree() {{
  const tc = document.getElementById("p2dTreeContainer");
  const cntEl = document.getElementById("p2dTreeCount");
  if (!tc) return;
  const prevScroll = tc.scrollTop;
  const q = (document.getElementById("p2dTreeSearch") && document.getElementById("p2dTreeSearch").value) || "";
  const searching = Boolean(q.trim());
  const detOpen = (key) => ((searching || p2dOpenKeys.has(key)) ? "open" : "");

  const groups = new Map();
  let shownAreas = 0;
  for (const a of p2dAreas) {{
    const grp = areaGroupLabel(a);
    const hay = [a.doc_code, a.doc_title, a.rel_path, grp].join(" ");
    if (!matchesQuery(hay, q)) continue;
    shownAreas++;
    if (!groups.has(grp)) groups.set(grp, []);
    groups.get(grp).push(a);
  }}

  if (cntEl) cntEl.textContent = `${{shownAreas}} planta(s)`;
  if (!shownAreas) {{
    tc.innerHTML = '<div class="muted" style="padding:10px">Nenhuma planta 2D encontrada.</div>';
    return;
  }}

  const html = Array.from(groups.entries())
    .sort((a, b) => a[0].localeCompare(b[0], "pt-BR", {{ numeric: true }}))
    .map(([grp, list]) => {{
      const gKey = "p2d:grp:" + grp;
      const itemsHtml = list.map(a => {{
        const pgs = a.interactivePages || [];
        const totSpots = pgs.reduce((acc, p) => acc + (p.hotspots || []).length, 0);
        const hasTitle = a.doc_title && a.doc_title !== a.doc_code;
        if (pgs.length <= 1) {{
          const active = (p2dState.areaRel === a.rel_path && p2dState.pageIdx === 0) ? "active" : "";
          return `<button type="button" class="node-btn ${{active}}" style="align-items:flex-start" data-p2d-area="${{esc(a.rel_path)}}" data-p2d-pidx="0" title="${{esc(a.doc_title || a.rel_path)}}">
            <span class="dot dot-${{a.orphanCount ? "LAYOUT_ONLY" : "OK"}}" style="margin-top:4px"></span>
            <span style="min-width:0;flex:1"><strong>${{esc(a.doc_code)}}</strong>${{hasTitle ? `<span class="p2d-doc-sub">${{esc(a.doc_title)}}</span>` : ""}}</span>
            <span class="node-sub">${{totSpots}} TAGs</span>
          </button>`;
        }}
        const aKey = "p2d:area:" + a.rel_path;
        const isAreaOpen = searching || p2dOpenKeys.has(aKey) || p2dState.areaRel === a.rel_path;
        const subBtns = pgs.map((pg, idx) => {{
          const active = (p2dState.areaRel === a.rel_path && p2dState.pageIdx === idx) ? "active" : "";
          return `<button type="button" class="node-btn ${{active}}" data-p2d-area="${{esc(a.rel_path)}}" data-p2d-pidx="${{idx}}">
            <span class="dot dot-OK"></span>
            <span>p.${{pg.page}}</span>
            <span class="node-sub">${{(pg.hotspots || []).length}} TAGs</span>
          </button>`;
        }}).join("");
        return `<details class="area-node" data-p2d-tkey="${{esc(aKey)}}" ${{isAreaOpen ? "open" : ""}}>
          <summary title="${{esc(a.doc_title || a.rel_path)}}"><div style="min-width:0;flex:1"><div class="area-top"><span><strong>${{esc(a.doc_code)}}</strong></span><span class="pill-meta">${{pgs.length}} fls · ${{totSpots}}</span></div>${{hasTitle ? `<span class="p2d-doc-sub">${{esc(a.doc_title)}}</span>` : ""}}</div></summary>
          <div>${{subBtns}}</div>
        </details>`;
      }}).join("");
      const isGrpOpen = searching || p2dOpenKeys.has(gKey) || list.some(a => a.rel_path === p2dState.areaRel);
      return `<details class="tree-sec" data-p2d-tkey="${{esc(gKey)}}" ${{isGrpOpen ? "open" : ""}}>
        <summary><span>${{esc(grp)}}</span><span>${{list.length}}</span></summary>
        <div class="tree-list">${{itemsHtml}}</div>
      </details>`;
    }}).join("");

  tc.innerHTML = html;
  tc.scrollTop = prevScroll;
}}

function loadPlanArea(areaRel, pageIdx = 0, targetTag = null) {{
  const a = p2dAreas.find(x => x.rel_path === areaRel) || p2dAreas[0];
  if (!a) {{ renderPlanTree(); renderPlanHotspots(); renderPlanDetail(); return; }}
  p2dState.areaRel = a.rel_path;
  p2dState.pageIdx = Math.max(0, Math.min((a.interactivePages || []).length - 1, pageIdx));
  p2dState.selectedTag = targetTag || null;
  p2dState.selectedSpotIdx = -1;

  const pg = _curPlanPage();
  const badge = document.getElementById("p2dActiveBadge");
  if (badge) badge.textContent = pg ? `${{a.doc_code}} · p.${{pg.page}}` : a.doc_code;
  renderPlanTree();

  const img = document.getElementById("p2dImg");
  if (pg && img) {{
    const onImgReady = () => {{
      renderPlanHotspots();
      renderPlanDetail();
      if (p2dState.selectedTag) {{
        const spot = (pg.hotspots || []).find(h => h.tag === p2dState.selectedTag);
        if (spot) {{ fitPlanView(); focusPlanSpot(spot, 2.2); return; }}
      }}
      fitPlanView();
    }};
    if (img.getAttribute("src") !== pg.pageRelPath) {{
      img.onload = onImgReady;
      img.src = pg.pageRelPath;
    }} else if (img.complete && img.naturalWidth > 0) {{
      onImgReady();
    }} else {{
      img.onload = onImgReady;
    }}
  }} else {{
    renderPlanHotspots();
    renderPlanDetail();
  }}
}}

function openInPlan2d(areaRel, pageNum, tag) {{
  const pBtn = document.querySelector('.mode-btn[data-mode="plan2d"]');
  if (pBtn) pBtn.click();
  ensurePlan2dInit();
  const a = p2dAreas.find(x => x.rel_path === areaRel) || p2dAreas[0];
  if (!a) return;
  let pidx = 0;
  if (pageNum) {{
    const found = (a.interactivePages || []).findIndex(p => p.page === pageNum);
    if (found >= 0) pidx = found;
  }}
  loadPlanArea(a.rel_path, pidx, tag || null);
}}

function ensurePlan2dInit() {{
  if (p2dState.inited) return;
  p2dState.inited = true;

  const p2dTreeEl = document.getElementById("p2dTreeContainer");
  if (p2dTreeEl) {{
    p2dTreeEl.addEventListener("toggle", (e) => {{
      const det = e.target;
      if (det && det.tagName === "DETAILS" && det.dataset.p2dTkey) {{
        if (det.open) p2dOpenKeys.add(det.dataset.p2dTkey);
        else p2dOpenKeys.delete(det.dataset.p2dTkey);
      }}
    }}, true);
    p2dTreeEl.addEventListener("click", (e) => {{
      const btn = e.target.closest("[data-p2d-area][data-p2d-pidx]");
      if (!btn) return;
      loadPlanArea(btn.dataset.p2dArea, Number(btn.dataset.p2dPidx), null);
    }});
  }}
  const p2dTreeSearchEl = document.getElementById("p2dTreeSearch");
  if (p2dTreeSearchEl) p2dTreeSearchEl.addEventListener("input", renderPlanTree);
  const p2dColBtn = document.getElementById("p2dCollapseBtn");
  if (p2dColBtn) {{
    p2dColBtn.addEventListener("click", () => {{
      p2dOpenKeys.clear();
      document.querySelectorAll("#p2dTreeContainer details[open]").forEach(d => {{ d.open = false; }});
    }});
  }}

  document.querySelectorAll(".q-pill[data-p2dfilter]").forEach(b => {{
    b.addEventListener("click", () => {{
      p2dState.filter = b.dataset.p2dfilter || "all";
      document.querySelectorAll(".q-pill[data-p2dfilter]").forEach(x => x.classList.toggle("active", x === b));
      renderPlanHotspots();
    }});
  }});

  document.getElementById("p2dShowBoxes").addEventListener("change", (e) => {{
    p2dState.showBoxes = e.target.checked;
    renderPlanHotspots();
  }});
  const p2dShowCabEl = document.getElementById("p2dShowCables");
  if (p2dShowCabEl) {{
    p2dShowCabEl.addEventListener("change", (e) => {{
      p2dState.showCables = e.target.checked;
      renderPlanHotspots();
    }});
  }}
  const p2dShowSecEl = document.getElementById("p2dShowSections");
  if (p2dShowSecEl) {{
    p2dShowSecEl.addEventListener("change", (e) => {{
      p2dState.showSections = e.target.checked;
      renderPlanHotspots();
    }});
  }}

  const p2dSearchEl = document.getElementById("p2dSearch");
  p2dSearchEl.addEventListener("input", () => {{
    p2dState.search = p2dSearchEl.value || "";
    renderPlanHotspots();
    const pg = _curPlanPage();
    const q = p2dState.search.trim();
    if (q && pg) {{
      const hits = (pg.hotspots || []).filter(h => matchesQuery(`${{h.tag}} ${{h.meaning || ""}}`, q));
      if (hits.length === 1) {{
        p2dState.selectedTag = hits[0].tag;
        p2dState.selectedSpotIdx = (pg.hotspots || []).indexOf(hits[0]);
        renderPlanHotspots();
        renderPlanDetail();
        focusPlanSpot(hits[0], 2.2);
      }}
    }}
  }});
  p2dSearchEl.addEventListener("keydown", (e) => {{
    if (e.key !== "Enter") return;
    const q = (p2dSearchEl.value || "").trim();
    const pg = _curPlanPage();
    if (!q || !pg) return;
    const hitIdx = (pg.hotspots || []).findIndex(h => matchesQuery(`${{h.tag}} ${{h.meaning || ""}}`, q));
    if (hitIdx >= 0) {{
      const h = pg.hotspots[hitIdx];
      p2dState.selectedTag = h.tag;
      p2dState.selectedSpotIdx = hitIdx;
      renderPlanHotspots();
      renderPlanDetail();
      focusPlanSpot(h, 2.2);
    }}
  }});

  const vp = document.getElementById("p2dViewport");
  vp.addEventListener("wheel", (e) => {{
    e.preventDefault();
    const rect = vp.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.18 : 0.85;
    const next = Math.max(0.35, Math.min(6.0, p2dState.scale * factor));
    p2dState.tx = sx - ((sx - p2dState.tx) / p2dState.scale) * next;
    p2dState.ty = sy - ((sy - p2dState.ty) / p2dState.scale) * next;
    p2dState.scale = next;
    applyPlanTransform();
  }}, {{ passive: false }});

  vp.addEventListener("mousedown", (e) => {{
    if (e.button !== 0) return;
    p2dState.panning = true;
    p2dState.dragDist = 0;
    p2dState.lastPtr = {{ x: e.clientX, y: e.clientY }};
    vp.classList.add("dragging");
  }});
  window.addEventListener("mousemove", (e) => {{
    if (!p2dState.panning) return;
    const dx = e.clientX - p2dState.lastPtr.x;
    const dy = e.clientY - p2dState.lastPtr.y;
    p2dState.dragDist += Math.hypot(dx, dy);
    p2dState.tx += dx;
    p2dState.ty += dy;
    p2dState.lastPtr = {{ x: e.clientX, y: e.clientY }};
    applyPlanTransform();
  }});
  window.addEventListener("mouseup", (e) => {{
    if (!p2dState.panning) return;
    p2dState.panning = false;
    vp.classList.remove("dragging");
    if (p2dState.dragDist <= 4) {{
      const spotEl = e.target.closest(".p2d-spot");
      if (spotEl) {{
        const sIdx = Number(spotEl.dataset.p2dIdx);
        const sKind = spotEl.dataset.p2dKind || "inst";
        const curPg = _curPlanPage();
        const spotObj = curPg && curPg.hotspots && curPg.hotspots[sIdx];
        if (sKind === "keyplan" && spotObj && spotObj.targetAreaRel) {{
          loadPlanArea(spotObj.targetAreaRel, 0, null);
          return;
        }}
        if (sKind === "section" && spotObj && spotObj.targetPage) {{
          const curArea = _curPlanArea();
          const tgtIdx = (curArea && curArea.interactivePages || []).findIndex(p => p.page === spotObj.targetPage);
          if (tgtIdx >= 0) {{
            p2dState.sectionBack = {{ fromPage: curPg.page, fromNormBbox: spotObj.normBbox, targetPage: spotObj.targetPage, label: spotObj.tag }};
            p2dState.selectedKind = "section";
            if (tgtIdx === p2dState.pageIdx) {{
              p2dState.selectedTag = spotObj.tag;
              p2dState.selectedSpotIdx = -1;
              renderPlanHotspots();
              renderPlanDetail();
              if (spotObj.targetNormBbox) focusPlanSpot({{ normBbox: spotObj.targetNormBbox }}, 2.2);
            }} else {{
              loadPlanArea(curArea.rel_path, tgtIdx, spotObj.tag);
              if (spotObj.targetNormBbox) {{
                setTimeout(() => focusPlanSpot({{ normBbox: spotObj.targetNormBbox }}, 2.0), 60);
              }}
            }}
            return;
          }}
        }}
        p2dState.selectedTag = spotEl.dataset.p2dTag;
        p2dState.selectedKind = sKind;
        p2dState.selectedSpotIdx = sIdx;
        renderPlanHotspots();
        renderPlanDetail();
      }}
    }}
  }});

  document.getElementById("p2dZoomIn").addEventListener("click", () => {{
    const cx = vp.clientWidth / 2, cy = vp.clientHeight / 2;
    const next = Math.min(6.0, p2dState.scale * 1.25);
    p2dState.tx = cx - ((cx - p2dState.tx) / p2dState.scale) * next;
    p2dState.ty = cy - ((cy - p2dState.ty) / p2dState.scale) * next;
    p2dState.scale = next;
    applyPlanTransform();
  }});
  document.getElementById("p2dZoomOut").addEventListener("click", () => {{
    const cx = vp.clientWidth / 2, cy = vp.clientHeight / 2;
    const next = Math.max(0.35, p2dState.scale * 0.8);
    p2dState.tx = cx - ((cx - p2dState.tx) / p2dState.scale) * next;
    p2dState.ty = cy - ((cy - p2dState.ty) / p2dState.scale) * next;
    p2dState.scale = next;
    applyPlanTransform();
  }});
  document.getElementById("p2dZoomFit").addEventListener("click", fitPlanView);

  document.getElementById("p2dDetailPane").addEventListener("click", (e) => {{
    if (e.target.closest("a")) return;
    const clr = e.target.closest("[data-p2d-clear]");
    if (clr) {{
      p2dState.selectedTag = null;
      p2dState.selectedSpotIdx = -1;
      renderPlanHotspots();
      renderPlanDetail();
      fitPlanView();
      return;
    }}
    const pick = e.target.closest("[data-p2d-pick]");
    if (pick) {{
      const idx = Number(pick.dataset.p2dPick);
      const pg = _curPlanPage();
      const spot = pg && pg.hotspots && pg.hotspots[idx];
      if (spot) {{
        p2dState.selectedTag = spot.tag;
        p2dState.selectedKind = spot.kind || "inst";
        p2dState.selectedSpotIdx = idx;
        renderPlanHotspots();
        renderPlanDetail();
        focusPlanSpot(spot, 2.2);
      }}
      return;
    }}
    const secBackBtn = e.target.closest("[data-p2d-sec-back]");
    if (secBackBtn) {{
      const backPgNum = Number(secBackBtn.dataset.p2dSecBack || 1);
      const backInfo = p2dState.sectionBack;
      const curArea = _curPlanArea();
      const backIdx = (curArea && curArea.interactivePages || []).findIndex(p => p.page === backPgNum);
      if (curArea && backIdx >= 0) {{
        p2dState.sectionBack = null;
        p2dState.selectedKind = "inst";
        if (backIdx === p2dState.pageIdx) {{
          p2dState.selectedTag = null;
          p2dState.selectedSpotIdx = -1;
          renderPlanHotspots();
          renderPlanDetail();
          if (backInfo && backInfo.fromNormBbox) focusPlanSpot({{ normBbox: backInfo.fromNormBbox }}, 2.0);
        }} else {{
          loadPlanArea(curArea.rel_path, backIdx, null);
          if (backInfo && backInfo.fromNormBbox) {{
            setTimeout(() => focusPlanSpot({{ normBbox: backInfo.fromNormBbox }}, 2.0), 60);
          }}
        }}
      }}
      return;
    }}
    const gotoBtn = e.target.closest("[data-p2d-goto-area]");
    if (gotoBtn) {{
      p2dState.selectedKind = gotoBtn.dataset.p2dGotoKind || "cable";
      openInPlan2d(gotoBtn.dataset.p2dGotoArea, Number(gotoBtn.dataset.p2dGotoPage || 1), gotoBtn.dataset.p2dGotoTag || "");
      return;
    }}
    const jmp = e.target.closest("[data-p2d-jump]");
    if (jmp) {{
      const tp = jmp.dataset.p2dJump;
      const gid = jmp.dataset.p2dId;
      if (tp === "explorer") {{
        const b = document.querySelector('.mode-btn[data-mode="explorer"]');
        if (b) b.click();
        selectNode("tag", gid);
      }} else if (tp === "missing") {{
        const b = document.querySelector('.mode-btn[data-mode="explorer"]');
        if (b) b.click();
        selectNode("missing", gid);
      }} else if (tp === "bom7002") {{
        qSelectedCode = gid;
        qFilter = "all";
        const qs = document.getElementById("qSearch");
        if (qs) qs.value = "";
        document.querySelectorAll(".q-pill[data-qfilter]").forEach(x => x.classList.toggle("active", x.dataset.qfilter === "all"));
        const b = document.querySelector('.mode-btn[data-mode="bom7002"]');
        if (b) b.click();
        renderQuantTable();
        renderQuantDetail(gid);
        const selRow = document.querySelector('#qTableWrap tr.selected');
        if (selRow) selRow.scrollIntoView({{ block: "center" }});
      }} else if (tp === "hookup") {{
        hkSelectedItem = Number(gid);
        const b = document.querySelector('.mode-btn[data-mode="hookup"]');
        if (b) b.click();
        renderHookupTable();
        renderHookupDetail(hkSelectedItem);
      }} else if (tp === "graph") {{
        const b = document.querySelector('.mode-btn[data-mode="graph"]');
        if (b) b.click();
        ensureGraphInit();
        focusEgoNode(gid);
      }}
      return;
    }}
    const card = e.target.closest("[data-crop]");
    if (card) openLightbox(card, "crop");
  }});

  if (p2dAreas.length) loadPlanArea(p2dAreas[0].rel_path, 0, null);
  else {{ renderPlanHotspots(); renderPlanDetail(); }}
}}

// ---- Draggable Pane Splitters ----
let expLeftW = 300, expRightW = 340, bomRightW = 420, graphRightW = 380, planLeftW = 280, planRightW = 360;
function bindSplitter(splitterId, onDrag) {{
  const el = document.getElementById(splitterId);
  if (!el) return;
  el.addEventListener("mousedown", (e) => {{
    e.preventDefault();
    el.classList.add("dragging");
    const onMove = (mv) => onDrag(mv.clientX, window.innerWidth);
    const onUp = () => {{
      el.classList.remove("dragging");
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
    }};
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
  }});
}}
bindSplitter("expSplitLeft", (cx, vw) => {{
  expLeftW = Math.round(Math.max(200, Math.min(vw * 0.5, cx)));
  document.getElementById("explorerView").style.gridTemplateColumns = `${{expLeftW}}px 6px 1fr 6px ${{expRightW}}px`;
}});
bindSplitter("expSplitRight", (cx, vw) => {{
  expRightW = Math.round(Math.max(200, Math.min(vw * 0.5, vw - cx)));
  document.getElementById("explorerView").style.gridTemplateColumns = `${{expLeftW}}px 6px 1fr 6px ${{expRightW}}px`;
}});
bindSplitter("bomSplitter", (cx, vw) => {{
  bomRightW = Math.round(Math.max(280, Math.min(vw * 0.75, vw - cx)));
  document.getElementById("bom7002View").style.gridTemplateColumns = `1fr 6px ${{bomRightW}}px`;
}});
bindSplitter("hookupSplitter", (cx, vw) => {{
  const w = Math.round(Math.max(280, Math.min(vw * 0.75, vw - cx)));
  document.getElementById("hookupView").style.gridTemplateColumns = `1fr 6px ${{w}}px`;
}});
bindSplitter("graphSplitter", (cx, vw) => {{
  graphRightW = Math.round(Math.max(260, Math.min(vw * 0.65, vw - cx)));
  document.getElementById("graphView").style.gridTemplateColumns = `1fr 6px ${{graphRightW}}px`;
  if (gState.inited) {{ resizeGraphCanvas(); drawGraph(); }}
}});
bindSplitter("planSplitLeft", (cx, vw) => {{
  planLeftW = Math.round(Math.max(190, Math.min(vw * 0.45, cx)));
  document.getElementById("plan2dView").style.gridTemplateColumns = `${{planLeftW}}px 6px 1fr 6px ${{planRightW}}px`;
}});
bindSplitter("planSplitRight", (cx, vw) => {{
  planRightW = Math.round(Math.max(260, Math.min(vw * 0.55, vw - cx)));
  document.getElementById("plan2dView").style.gridTemplateColumns = `${{planLeftW}}px 6px 1fr 6px ${{planRightW}}px`;
}});

renderTree();
renderCenter();
</script>
</body>
</html>
"""
    with open(long_path(path), "w", encoding="utf-8") as f:
        f.write(html_doc)
    return strip_long_path(os.path.abspath(path))


def generate_report(
    conn: sqlite3.Connection,
    out_dir: str,
    formats: Iterable[str] = ("md", "csv", "html", "json"),
    *,
    profile_name: str = "auto",
    scope: Optional[str] = None,
    memorial_path: Optional[str] = None,
    latest_only: bool = True,
    max_tags: int = 2000,
    with_crops: bool = False,
    max_crops: int = 120,
) -> Dict[str, Any]:
    """Build canonical IR, optionally render PDF evidence crops, and emit requested formats."""
    model = build_report_model(
        conn,
        profile_name=profile_name,
        scope=scope,
        memorial_path=memorial_path,
        latest_only=latest_only,
        max_tags=max_tags,
    )
    os.makedirs(long_path(out_dir), exist_ok=True)
    model["meta"]["projectRelPrefix"] = _compute_rel_prefix(model["meta"].get("projectDir", ""), out_dir)
    written: List[str] = []

    if with_crops:
        crop_files = _render_evidence_crops(model, out_dir, conn=conn, max_crops=max_crops)
        written.extend(crop_files)
    else:
        crop_files = []

    seen_fmts: Set[str] = set()
    for raw_fmt in formats:
        fmt = raw_fmt.strip().lower()
        if not fmt or fmt in seen_fmts:
            continue
        seen_fmts.add(fmt)
        if fmt == "json":
            written.append(render_json(model, out_dir))
        elif fmt == "md":
            written.append(render_markdown(model, out_dir))
        elif fmt == "csv":
            written.extend(render_csv(model, out_dir))
        elif fmt == "html":
            written.append(render_html(model, out_dir))
        else:
            raise ValueError(f"Unsupported report format '{fmt}' (expected md, csv, html, json).")

    return {
        "outDir": strip_long_path(os.path.abspath(out_dir)),
        "profileUsed": model["meta"]["profileUsed"],
        "scope": model["meta"]["scope"],
        "memorialPath": model["meta"]["memorialPath"],
        "cropsGenerated": len(crop_files),
        "metrics": model["metrics"],
        "writtenFiles": written,
    }
