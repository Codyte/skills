"""Revision diff engine for comparing two indexed SQLite DBs, snapshots, or in-DB emissions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .bom import (
    BOILERPLATE_TOKENS,
    DITTO_TOKENS,
    SCOPE_LABEL_RE,
    _extract_lc_codes_from_xlsx,
    parse_memorial,
)
from .db import connect_db
from .paths import default_db_path, long_path, strip_long_path
from .profiles import classify_doc_role, load_profile
from .quantities import _parse_number, _parse_qty_and_unit, extract_lc_quantities_from_xlsx

VALID_SECTIONS = ("drawings", "tags", "bom")
DEFAULT_INLINE_CAP_BYTES = 9500

_EXT_PRIORITY = {
    ".pdf": 0,
    ".dwg": 1,
    ".xlsm": 2,
    ".xlsx": 3,
    ".docx": 4,
}

_REV_STRIP_RE = re.compile(r"[\s_-]*Rev\.?\s*\d+(?:\.\d+)?", re.IGNORECASE)


def _norm_rel(path: str) -> str:
    return path.replace("\\", "/")


def _norm_code(code: str) -> str:
    return re.sub(r"\s+", " ", code.strip()).upper()


def _drawing_key(doc_code: Optional[str], rel_path: str, rev: Optional[str]) -> str:
    if doc_code and doc_code.strip():
        return _norm_code(doc_code)
    norm = _norm_rel(rel_path)
    if rev:
        dirname, fname = os.path.split(norm)
        stem, ext = os.path.splitext(fname)
        stripped = _REV_STRIP_RE.sub("", stem).strip(" _-")
        if stripped:
            return f"{dirname}/{stripped}{ext}" if dirname else f"{stripped}{ext}"
    return norm


def _chunked(items: Sequence[str], size: int = 400) -> List[List[str]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _merge_bom_item(
    bom_map: Dict[str, Dict[str, Any]],
    codigo: str,
    *,
    descricao: str = "",
    disciplina: str = "",
    qty: Optional[float] = None,
    unit: str = "",
    occurrences: int = 0,
    source: str = "",
) -> None:
    code_u = _norm_code(codigo)
    if not code_u:
        return
    entry = bom_map.get(code_u)
    if entry is None:
        entry = {
            "codigo": code_u,
            "descricao": "",
            "disciplina": "",
            "qty": None,
            "unit": "",
            "occurrences": 0,
            "sources": set(),
        }
        bom_map[code_u] = entry

    desc_clean = re.sub(r"\s+", " ", (descricao or "").strip())
    if desc_clean and not entry["descricao"]:
        entry["descricao"] = desc_clean
    disc_clean = re.sub(r"\s+", " ", (disciplina or "").strip())
    if disc_clean and not entry["disciplina"]:
        entry["disciplina"] = disc_clean
    if qty is not None:
        prev_q = entry["qty"] or 0.0
        entry["qty"] = round(prev_q + float(qty), 4)
    if unit and not entry["unit"]:
        entry["unit"] = unit.strip()
    if occurrences:
        entry["occurrences"] += int(occurrences)
    if source:
        entry["sources"].add(source)


def _finalize_bom_map(bom_map: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for code in sorted(bom_map.keys()):
        it = bom_map[code]
        out[code] = {
            "codigo": code,
            "descricao": it["descricao"],
            "disciplina": it["disciplina"],
            "qty": round(float(it["qty"]), 4) if it["qty"] is not None else None,
            "unit": it["unit"],
            "occurrences": int(it["occurrences"]),
            "sources": sorted(it["sources"]),
        }
    return out


def _extract_bom_from_sqlite_chunks(
    conn: sqlite3.Connection,
    sha256: str,
    source_key: str,
    bom_map: Dict[str, Dict[str, Any]],
) -> None:
    """Fallback BOM extraction from stored xlsx_row chunks when source files are absent on disk."""
    rows = conn.execute(
        "SELECT location, row_num, text FROM chunks WHERE sha256 = ? AND kind = 'xlsx_row' ORDER BY location, row_num, id",
        (sha256,),
    ).fetchall()
    if not rows:
        return

    by_sheet: Dict[str, List[Tuple[int, List[str]]]] = {}
    for r in rows:
        loc = r["location"] or ""
        sname = loc.split("!R", 1)[0] if "!R" in loc else "Sheet"
        cells = [c.strip() for c in (r["text"] or "").split(" | ")]
        by_sheet.setdefault(sname, []).append((int(r["row_num"] or 0), cells))

    for sname, srows in by_sheet.items():
        if sname.strip().upper() == "CAPA":
            continue
        srows.sort(key=lambda x: x[0])
        col_map: Dict[str, int] = {}
        mode: Optional[str] = None
        last_code: Optional[str] = None

        for _rnum, cells in srows:
            joined = " ".join(cells).upper()
            has_cod_hdr = any(k in joined for k in ("CÓD. ENG", "COD. ENG", "COD.ENG"))
            if has_cod_hdr or ("DESCRI" in joined and ("AGRUPAMENTO" in joined or "CODIGO" in joined or "CÓDIGO" in joined)):
                col_map.clear()
                for idx, h in enumerate(cells):
                    hu = h.strip().upper()
                    if "CÓD. ENG" in hu or "COD. ENG" in hu or "COD.ENG" in hu or hu in ("CODIGO", "CÓDIGO"):
                        col_map.setdefault("codigo", idx)
                    elif "DESCRI" in hu and "descricao" not in col_map:
                        col_map["descricao"] = idx
                    elif "AGRUPAMENTO" in hu or "DISCIPLINA" in hu:
                        col_map["disciplina"] = idx
                    elif any(k in hu for k in ("QTD", "QUANT", "COMP", "QTY")):
                        col_map.setdefault("qty", idx)
                    elif hu in ("UN", "UNID", "UNIDADE", "UNIT"):
                        col_map.setdefault("unit", idx)
                if "codigo" in col_map:
                    mode = "memorial" if ("descricao" in col_map or "disciplina" in col_map) else "lc"
                    last_code = None
                continue

            if not mode or "codigo" not in col_map:
                continue
            ci = col_map["codigo"]
            if ci >= len(cells):
                continue
            raw_code = cells[ci].strip()
            if not raw_code:
                continue
            if raw_code in DITTO_TOKENS:
                if not last_code:
                    continue
                code = last_code
            else:
                code = _norm_code(raw_code)

            if (
                not code
                or code in BOILERPLATE_TOKENS
                or re.match(r"^-+$", code)
                or re.match(r"^\d+(?:[.,]\d+)?$", code)
                or SCOPE_LABEL_RE.search(code)
            ):
                if SCOPE_LABEL_RE.search(code):
                    last_code = code
                else:
                    last_code = None
                continue

            last_code = code
            desc = cells[col_map["descricao"]] if "descricao" in col_map and col_map["descricao"] < len(cells) else ""
            disc = cells[col_map["disciplina"]] if "disciplina" in col_map and col_map["disciplina"] < len(cells) else ""
            qty_val: Optional[float] = None
            unit_val = cells[col_map["unit"]] if "unit" in col_map and col_map["unit"] < len(cells) else ""
            if "qty" in col_map and col_map["qty"] < len(cells):
                q, u = _parse_qty_and_unit(cells[col_map["qty"]])
                qty_val = q if q is not None else _parse_number(cells[col_map["qty"]])
                if u and not unit_val:
                    unit_val = u

            _merge_bom_item(
                bom_map,
                code,
                descricao=desc,
                disciplina=disc,
                qty=qty_val,
                unit=unit_val,
                occurrences=1 if mode == "lc" else 0,
                source=source_key,
            )


def _extract_bom_from_sqlite(
    conn: sqlite3.Connection,
    file_rows: List[sqlite3.Row],
    proj_dir: Optional[str],
) -> Dict[str, Dict[str, Any]]:
    bom_map: Dict[str, Dict[str, Any]] = {}
    profile = load_profile("auto", conn)

    # Deduplicate spreadsheets by doc_code (prefer .xlsm over .xlsx)
    xlsx_rows = sorted(
        [r for r in file_rows if r["ext"] in (".xlsx", ".xlsm")],
        key=lambda r: (0 if r["ext"] == ".xlsm" else 1, r["rel_path"]),
    )
    seen_doc_codes: Set[str] = set()
    for r in xlsx_rows:
        rel = r["rel_path"]
        dc_norm = re.sub(r"\s+", "", r["doc_code"].strip()).upper() if r["doc_code"] else ""
        if dc_norm:
            if dc_norm in seen_doc_codes:
                continue
            seen_doc_codes.add(dc_norm)

        src_key = _drawing_key(r["doc_code"], rel, r["rev"])
        full_path = os.path.join(proj_dir, rel) if proj_dir else ""
        on_disk = bool(full_path and os.path.exists(long_path(full_path)))

        if not on_disk:
            _extract_bom_from_sqlite_chunks(conn, r["sha256"], src_key, bom_map)
            continue

        role = classify_doc_role(rel, r["doc_code"], r["ext"], profile)
        parsed_any = False

        if role == "catalog" or "7002" in rel:
            try:
                parsed = parse_memorial(full_path)
                for it in parsed.get("items", []):
                    _merge_bom_item(
                        bom_map,
                        it["codigo"],
                        descricao=it.get("descricao", ""),
                        disciplina=it.get("disciplina", ""),
                        source=src_key,
                    )
                    parsed_any = True
            except Exception:
                pass

        if not parsed_any:
            # Try structured LC quantities first, then code counts
            qty_by_code: Dict[str, Tuple[float, str]] = {}
            try:
                lc_q = extract_lc_quantities_from_xlsx(full_path, doc_code=r["doc_code"], rel_path=rel)
                for qit in lc_q:
                    c = _norm_code(qit["codigo"])
                    prev_q, prev_u = qty_by_code.get(c, (0.0, ""))
                    qty_by_code[c] = (round(prev_q + float(qit.get("qty") or 0.0), 4), prev_u or qit.get("unit", ""))
            except Exception:
                pass

            try:
                counts, _samples, _scopes = _extract_lc_codes_from_xlsx(full_path)
                for code, cnt in counts.items():
                    q_val, u_val = qty_by_code.get(code, (None, ""))
                    _merge_bom_item(
                        bom_map,
                        code,
                        qty=q_val,
                        unit=u_val,
                        occurrences=cnt,
                        source=src_key,
                    )
                    parsed_any = True
            except Exception:
                pass

        if not parsed_any:
            # Generic fallback: try parse_memorial on other spreadsheets (e.g. custom BOM sheets)
            try:
                parsed = parse_memorial(full_path)
                for it in parsed.get("items", []):
                    _merge_bom_item(
                        bom_map,
                        it["codigo"],
                        descricao=it.get("descricao", ""),
                        disciplina=it.get("disciplina", ""),
                        source=src_key,
                    )
            except Exception:
                pass

    return _finalize_bom_map(bom_map)


def extract_snapshot_from_sqlite(
    db_path: str,
    *,
    scope: Optional[str] = None,
    rev_filter: Optional[str] = None,
    latest_only: bool = True,
    source_label: Optional[str] = None,
    kind: str = "sqlite",
) -> Dict[str, Any]:
    """Extract a canonical revision snapshot (drawings, tags, bom) from a proj SQLite DB."""
    if not os.path.exists(long_path(db_path)):
        raise FileNotFoundError(f"SQLite index not found: {db_path}")

    conn = connect_db(db_path)
    try:
        meta_row = conn.execute("SELECT value FROM meta WHERE key = 'project_dir'").fetchone()
        proj_dir = meta_row["value"] if meta_row else None

        where = ["1=1"]
        params: List[Any] = []
        if latest_only and not rev_filter:
            where.append("is_latest = 1")
        if rev_filter:
            where.append("(UPPER(COALESCE(emissao, '')) = UPPER(?) OR LOWER(rel_path) LIKE ?)")
            params.extend([rev_filter.strip(), f"%{rev_filter.strip().lower()}%"])
        if scope:
            where.append("LOWER(rel_path) LIKE ?")
            params.append(f"%{scope.strip().lower()}%")

        file_rows = conn.execute(
            f"""
            SELECT id, rel_path, ext, size, sha256, doc_code, rev, rev_num,
                   emissao, is_old, is_latest, pages, annots, status
            FROM files
            WHERE {' AND '.join(where)}
            ORDER BY doc_code NULLS LAST, rel_path
            """,
            params,
        ).fetchall()

        # 1. Drawings grouped by canonical drawing key
        grouped: Dict[str, List[sqlite3.Row]] = {}
        sha_to_dkeys: Dict[str, Set[str]] = {}
        for r in file_rows:
            dkey = _drawing_key(r["doc_code"], r["rel_path"], r["rev"])
            grouped.setdefault(dkey, []).append(r)
            sha_to_dkeys.setdefault(r["sha256"], set()).add(dkey)

        drawings: Dict[str, Dict[str, Any]] = {}
        for dkey in sorted(grouped.keys()):
            items = grouped[dkey]
            items_sorted = sorted(
                items,
                key=lambda x: (_EXT_PRIORITY.get(x["ext"], 99), -(x["rev_num"] or -1.0), x["rel_path"]),
            )
            primary = items_sorted[0]
            exts = sorted({x["ext"] for x in items})
            rels = sorted({_norm_rel(x["rel_path"]) for x in items})
            if len(items) == 1:
                digest = primary["sha256"][:16]
            else:
                h = hashlib.sha256()
                for ext_sha in sorted({(x["ext"], x["sha256"]) for x in items}):
                    h.update(f"{ext_sha[0]}:{ext_sha[1]}\n".encode("utf-8"))
                digest = h.hexdigest()[:16]

            rev_val = primary["rev"]
            if rev_val is None:
                for x in items_sorted:
                    if x["rev"] is not None:
                        rev_val = x["rev"]
                        break

            drawings[dkey] = {
                "key": dkey,
                "doc_code": primary["doc_code"],
                "rel_path": _norm_rel(primary["rel_path"]),
                "rev": rev_val,
                "pages": max(int(x["pages"] or 0) for x in items),
                "annots": max(int(x["annots"] or 0) for x in items),
                "sha256": digest,
                "status": primary["status"] or "ok",
                "exts": exts,
                "files": rels,
            }

        # 2. Tags from entities table
        tags_raw: Dict[str, Dict[str, Any]] = {}
        shas = sorted(sha_to_dkeys.keys())
        for batch in _chunked(shas):
            ph = ",".join("?" for _ in batch)
            ent_rows = conn.execute(
                f"""
                SELECT sha256, kind, value
                FROM entities
                WHERE sha256 IN ({ph})
                  AND kind IN ('inst_tag', 'cable_tag')
                ORDER BY value, kind
                """,
                batch,
            ).fetchall()
            for e in ent_rows:
                val = _norm_code(e["value"])
                entry = tags_raw.setdefault(val, {"tag": val, "kind": e["kind"], "docs": set()})
                if entry["kind"] != "inst_tag" and e["kind"] == "inst_tag":
                    entry["kind"] = "inst_tag"
                entry["docs"].update(sha_to_dkeys.get(e["sha256"], ()))

        tags: Dict[str, Dict[str, Any]] = {}
        for tval in sorted(tags_raw.keys()):
            docs_sorted = sorted(tags_raw[tval]["docs"])
            tags[tval] = {
                "tag": tval,
                "kind": tags_raw[tval]["kind"],
                "docs": docs_sorted,
                "docCount": len(docs_sorted),
            }

        # 3. BOM items
        bom = _extract_bom_from_sqlite(conn, file_rows, proj_dir)

        return {
            "source": source_label or strip_long_path(os.path.abspath(db_path)),
            "kind": kind,
            "drawings": drawings,
            "tags": tags,
            "bom": bom,
        }
    finally:
        conn.close()


def load_snapshot_from_json(json_path: str) -> Dict[str, Any]:
    """Load a revision snapshot from a native JSON snapshot or proj report_model.json."""
    if not os.path.exists(long_path(json_path)):
        raise FileNotFoundError(f"Snapshot JSON not found: {json_path}")

    with open(long_path(json_path), "r", encoding="utf-8") as f:
        raw = json.load(f)

    if isinstance(raw, dict) and isinstance(raw.get("data"), dict) and "ok" in raw:
        raw = raw["data"]
    if not isinstance(raw, dict):
        raise ValueError(f"Snapshot JSON must be an object: {json_path}")

    drawings: Dict[str, Dict[str, Any]] = {}
    tags: Dict[str, Dict[str, Any]] = {}
    bom_map: Dict[str, Dict[str, Any]] = {}

    # Detect report_model.json schema vs native snapshot schema
    is_report_model = any(k in raw for k in ("traceMatrix", "catalogAudit", "areasSummary", "inventory"))

    if is_report_model:
        inv_files = (raw.get("inventory") or {}).get("files") or raw.get("areasSummary") or []
        for it in inv_files:
            if not isinstance(it, dict):
                continue
            rel = _norm_rel(str(it.get("rel_path") or it.get("doc_code") or ""))
            dkey = _drawing_key(it.get("doc_code"), rel, it.get("rev"))
            if not dkey:
                continue
            drawings[dkey] = {
                "key": dkey,
                "doc_code": it.get("doc_code"),
                "rel_path": rel,
                "rev": it.get("rev"),
                "pages": int(it.get("pages") or 0),
                "annots": int(it.get("annots") or 0),
                "sha256": str(it.get("sha256") or "")[:16],
                "status": str(it.get("status") or "ok"),
                "exts": sorted([it["ext"]]) if it.get("ext") else [],
                "files": [rel] if rel else [],
            }

        for t in raw.get("traceMatrix") or []:
            if not isinstance(t, dict) or not t.get("tag"):
                continue
            tval = _norm_code(str(t["tag"]))
            docs_set: Set[str] = set()
            for ev in t.get("evidences") or []:
                if isinstance(ev, dict):
                    dc = ev.get("doc_code") or ev.get("rel_path")
                    if dc:
                        docs_set.add(_drawing_key(ev.get("doc_code"), str(ev.get("rel_path") or dc), ev.get("rev")))
            for d in t.get("docs") or []:
                docs_set.add(str(d))
            docs_sorted = sorted(docs_set)
            tags[tval] = {
                "tag": tval,
                "kind": str(t.get("kind") or "inst_tag"),
                "docs": docs_sorted,
                "docCount": len(docs_sorted),
            }

        cat_items = (raw.get("catalogAudit") or {}).get("catalogItems") or []
        for it in cat_items:
            if isinstance(it, dict) and it.get("codigo"):
                _merge_bom_item(
                    bom_map,
                    str(it["codigo"]),
                    descricao=str(it.get("descricao") or ""),
                    disciplina=str(it.get("disciplina") or ""),
                )
        for qit in (raw.get("quantities") or {}).get("items") or []:
            if isinstance(qit, dict) and qit.get("codigo"):
                _merge_bom_item(
                    bom_map,
                    str(qit["codigo"]),
                    descricao=str(qit.get("descricao") or ""),
                    qty=qit.get("totalQty"),
                    unit=str(qit.get("unit") or ""),
                    occurrences=int(qit.get("occurrences") or 0),
                )
    else:
        raw_drawings = raw.get("drawings") or []
        d_iter: Iterable[Tuple[Optional[str], Any]] = (
            raw_drawings.items() if isinstance(raw_drawings, dict) else [(None, x) for x in raw_drawings]
        )
        for k_hint, it in d_iter:
            if not isinstance(it, dict):
                continue
            rel = _norm_rel(str(it.get("rel_path") or k_hint or ""))
            dkey = str(it.get("key") or k_hint or _drawing_key(it.get("doc_code"), rel, it.get("rev")))
            if not dkey:
                continue
            drawings[dkey] = {
                "key": dkey,
                "doc_code": it.get("doc_code"),
                "rel_path": rel,
                "rev": it.get("rev"),
                "pages": int(it.get("pages") or 0),
                "annots": int(it.get("annots") or 0),
                "sha256": str(it.get("sha256") or "")[:16],
                "status": str(it.get("status") or "ok"),
                "exts": sorted(it.get("exts") or []),
                "files": sorted(_norm_rel(p) for p in (it.get("files") or ([rel] if rel else []))),
            }

        raw_tags = raw.get("tags") or []
        t_iter: Iterable[Tuple[Optional[str], Any]] = (
            raw_tags.items() if isinstance(raw_tags, dict) else [(None, x) for x in raw_tags]
        )
        for k_hint, it in t_iter:
            if isinstance(it, str):
                tval = _norm_code(it)
                tags[tval] = {"tag": tval, "kind": "inst_tag", "docs": [], "docCount": 0}
                continue
            if not isinstance(it, dict):
                continue
            tval = _norm_code(str(it.get("tag") or k_hint or ""))
            if not tval:
                continue
            docs_sorted = sorted(str(d) for d in (it.get("docs") or []))
            tags[tval] = {
                "tag": tval,
                "kind": str(it.get("kind") or "inst_tag"),
                "docs": docs_sorted,
                "docCount": len(docs_sorted),
            }

        raw_bom = raw.get("bom") or raw.get("items") or []
        b_iter: Iterable[Tuple[Optional[str], Any]] = (
            raw_bom.items() if isinstance(raw_bom, dict) else [(None, x) for x in raw_bom]
        )
        for k_hint, it in b_iter:
            if not isinstance(it, dict):
                continue
            code = str(it.get("codigo") or it.get("code") or k_hint or "")
            if not code:
                continue
            q_val = it.get("qty")
            if q_val is None and "totalQty" in it:
                q_val = it.get("totalQty")
            sources = it.get("sources") or []
            src_str = sources[0] if isinstance(sources, list) and sources else str(it.get("source") or "")
            _merge_bom_item(
                bom_map,
                code,
                descricao=str(it.get("descricao") or it.get("description") or ""),
                disciplina=str(it.get("disciplina") or ""),
                qty=float(q_val) if q_val is not None else None,
                unit=str(it.get("unit") or ""),
                occurrences=int(it.get("occurrences") or 0),
                source=src_str,
            )
            if isinstance(sources, list) and len(sources) > 1:
                bom_map[_norm_code(code)]["sources"].update(str(s) for s in sources)

    return {
        "source": strip_long_path(os.path.abspath(json_path)),
        "kind": "report_model" if is_report_model else "snapshot",
        "drawings": dict(sorted(drawings.items())),
        "tags": dict(sorted(tags.items())),
        "bom": _finalize_bom_map(bom_map),
    }


def load_revision_source(
    source: str,
    *,
    db_path: Optional[str] = None,
    project_dir: Optional[str] = None,
    scope: Optional[str] = None,
    latest_only: bool = True,
) -> Dict[str, Any]:
    """Resolve and load a revision snapshot from a SQLite DB, project dir, JSON snapshot, or in-DB emission filter."""
    lp = long_path(source)
    if os.path.isdir(lp):
        resolved_db = default_db_path(source)
        if not os.path.exists(long_path(resolved_db)):
            raise FileNotFoundError(f"Index not found in directory: {resolved_db}. Run `proj index <dir>` first.")
        return extract_snapshot_from_sqlite(
            resolved_db,
            scope=scope,
            latest_only=latest_only,
            source_label=strip_long_path(os.path.abspath(source)),
            kind="sqlite_dir",
        )
    if os.path.isfile(lp):
        if source.lower().endswith(".json"):
            return load_snapshot_from_json(source)
        return extract_snapshot_from_sqlite(
            source,
            scope=scope,
            latest_only=latest_only,
            kind="sqlite",
        )

    # Not a filesystem path: treat as an in-DB emission/path filter when --db or --dir is supplied
    resolved_db = db_path or (default_db_path(project_dir) if project_dir else None)
    if resolved_db and os.path.exists(long_path(resolved_db)):
        return extract_snapshot_from_sqlite(
            resolved_db,
            scope=scope,
            rev_filter=source,
            latest_only=False,
            source_label=f"{strip_long_path(os.path.abspath(resolved_db))}::{source}",
            kind="db_scope",
        )

    raise FileNotFoundError(
        f"Revision source not found: {source}. Pass a .sqlite DB, indexed project dir, .json snapshot, "
        "or an emission/path filter with --db / --dir."
    )


def _diff_drawings(
    base_d: Dict[str, Dict[str, Any]],
    target_d: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    base_keys = set(base_d.keys())
    target_keys = set(target_d.keys())

    added = [target_d[k] for k in sorted(target_keys - base_keys)]
    removed = [base_d[k] for k in sorted(base_keys - target_keys)]
    changed: List[Dict[str, Any]] = []
    unchanged = 0

    for k in sorted(base_keys & target_keys):
        b = base_d[k]
        t = target_d[k]
        diffs: Dict[str, Dict[str, Any]] = {}
        for field in ("rev", "sha256", "pages", "annots", "status"):
            if b.get(field) != t.get(field):
                diffs[field] = {"from": b.get(field), "to": t.get(field)}
        if diffs:
            changed.append(
                {
                    "key": k,
                    "doc_code": t.get("doc_code") or b.get("doc_code"),
                    "fromPath": b.get("rel_path"),
                    "toPath": t.get("rel_path"),
                    "changes": diffs,
                }
            )
        else:
            unchanged += 1

    counts = {
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "unchanged": unchanged,
    }
    return {"added": added, "removed": removed, "changed": changed}, counts


def _diff_tags(
    base_t: Dict[str, Dict[str, Any]],
    target_t: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    base_keys = set(base_t.keys())
    target_keys = set(target_t.keys())

    added = [target_t[k] for k in sorted(target_keys - base_keys)]
    removed = [base_t[k] for k in sorted(base_keys - target_keys)]
    changed: List[Dict[str, Any]] = []
    unchanged = 0

    for k in sorted(base_keys & target_keys):
        b = base_t[k]
        t = target_t[k]
        b_docs = set(b.get("docs") or [])
        t_docs = set(t.get("docs") or [])
        added_docs = sorted(t_docs - b_docs)
        removed_docs = sorted(b_docs - t_docs)
        kind_changed = b.get("kind") != t.get("kind")
        if added_docs or removed_docs or kind_changed:
            item: Dict[str, Any] = {
                "tag": k,
                "kind": t.get("kind"),
                "fromDocCount": len(b_docs),
                "toDocCount": len(t_docs),
                "addedDocs": added_docs,
                "removedDocs": removed_docs,
            }
            if kind_changed:
                item["kindChange"] = {"from": b.get("kind"), "to": t.get("kind")}
            changed.append(item)
        else:
            unchanged += 1

    counts = {
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "unchanged": unchanged,
    }
    return {"added": added, "removed": removed, "changed": changed}, counts


def _diff_bom(
    base_b: Dict[str, Dict[str, Any]],
    target_b: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    base_keys = set(base_b.keys())
    target_keys = set(target_b.keys())

    added = [target_b[k] for k in sorted(target_keys - base_keys)]
    removed = [base_b[k] for k in sorted(base_keys - target_keys)]
    changed: List[Dict[str, Any]] = []
    unchanged = 0

    for k in sorted(base_keys & target_keys):
        b = base_b[k]
        t = target_b[k]
        diffs: Dict[str, Dict[str, Any]] = {}
        for field in ("descricao", "disciplina", "qty", "unit", "occurrences"):
            bv = b.get(field)
            tv = t.get(field)
            if bv != tv:
                change: Dict[str, Any] = {"from": bv, "to": tv}
                if field in ("qty", "occurrences") and bv is not None and tv is not None:
                    delta = round(float(tv) - float(bv), 4)
                    change["delta"] = int(delta) if field == "occurrences" else delta
                diffs[field] = change
        if diffs:
            changed.append(
                {
                    "codigo": k,
                    "descricao": t.get("descricao") or b.get("descricao") or "",
                    "changes": diffs,
                }
            )
        else:
            unchanged += 1

    counts = {
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "unchanged": unchanged,
    }
    return {"added": added, "removed": removed, "changed": changed}, counts


def diff_revisions(
    base_source: str,
    target_source: str,
    *,
    db_path: Optional[str] = None,
    project_dir: Optional[str] = None,
    scope: Optional[str] = None,
    latest_only: bool = True,
    sections: Optional[Sequence[str]] = None,
    limit: int = 0,
) -> Dict[str, Any]:
    """Compare two indexed revisions and return deterministic diff data."""
    if sections:
        active_sections = tuple(s.strip().lower() for s in sections if s.strip())
        invalid = [s for s in active_sections if s not in VALID_SECTIONS]
        if invalid:
            raise ValueError(f"Invalid --only section(s): {', '.join(invalid)}. Valid: drawings, tags, bom.")
    else:
        active_sections = VALID_SECTIONS

    base_snap = load_revision_source(
        base_source,
        db_path=db_path,
        project_dir=project_dir,
        scope=scope,
        latest_only=latest_only,
    )
    target_snap = load_revision_source(
        target_source,
        db_path=db_path,
        project_dir=project_dir,
        scope=scope,
        latest_only=latest_only,
    )

    drawings_diff, drawings_counts = _diff_drawings(base_snap["drawings"], target_snap["drawings"])
    tags_diff, tags_counts = _diff_tags(base_snap["tags"], target_snap["tags"])
    bom_diff, bom_counts = _diff_bom(base_snap["bom"], target_snap["bom"])

    all_diffs = {
        "drawings": drawings_diff,
        "tags": tags_diff,
        "bom": bom_diff,
    }
    all_counts = {
        "drawings": drawings_counts,
        "tags": tags_counts,
        "bom": bom_counts,
    }

    if limit and limit > 0:
        for sec in active_sections:
            for bucket in ("added", "removed", "changed"):
                all_diffs[sec][bucket] = all_diffs[sec][bucket][:limit]

    total_added = sum(all_counts[s]["added"] for s in active_sections)
    total_removed = sum(all_counts[s]["removed"] for s in active_sections)
    total_changed = sum(all_counts[s]["changed"] for s in active_sections)

    result: Dict[str, Any] = {
        "base": {
            "source": base_snap["source"],
            "kind": base_snap["kind"],
            "drawingsCount": len(base_snap["drawings"]),
            "tagsCount": len(base_snap["tags"]),
            "bomCount": len(base_snap["bom"]),
        },
        "target": {
            "source": target_snap["source"],
            "kind": target_snap["kind"],
            "drawingsCount": len(target_snap["drawings"]),
            "tagsCount": len(target_snap["tags"]),
            "bomCount": len(target_snap["bom"]),
        },
        "scope": scope,
        "latestOnly": latest_only,
        "sections": list(active_sections),
        "hasChanges": bool(total_added or total_removed or total_changed),
        "summary": {
            **{s: all_counts[s] for s in active_sections},
            "totalAdded": total_added,
            "totalRemoved": total_removed,
            "totalChanged": total_changed,
        },
    }
    for sec in active_sections:
        result[sec] = all_diffs[sec]
    return result


def cap_diff_payload_for_inline(
    verb: str,
    data: Dict[str, Any],
    *,
    max_bytes: int = DEFAULT_INLINE_CAP_BYTES,
    project_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Ensure the serialized CLI envelope fits strictly within max_bytes; spill full JSON when oversized."""
    full_payload = {"ok": True, "verb": verb, "data": data}
    raw_bytes = json.dumps(full_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw_bytes) <= max_bytes:
        return full_payload

    spill_dir = (
        os.path.join(os.path.abspath(project_dir), ".proj-cache", "spill")
        if project_dir
        else os.path.join(os.getcwd(), ".proj-cache", "spill")
    )
    os.makedirs(long_path(spill_dir), exist_ok=True)
    spill_file = os.path.join(spill_dir, f"{verb.replace(' ', '_')}_{os.getpid()}.json")
    with open(long_path(spill_file), "w", encoding="utf-8") as f:
        json.dump(full_payload, f, ensure_ascii=False, indent=2)

    sections = [s for s in VALID_SECTIONS if s in data and isinstance(data[s], dict)]
    max_len = 0
    for sec in sections:
        for bucket in ("added", "removed", "changed"):
            max_len = max(max_len, len(data[sec].get(bucket) or []))

    def _build_trimmed(per_bucket_cap: int) -> Dict[str, Any]:
        trimmed_data = dict(data)
        trimmed_data["truncated"] = True
        trimmed_data["totalBytes"] = len(raw_bytes)
        trimmed_data["limitBytes"] = max_bytes
        trimmed_data["perBucketLimit"] = per_bucket_cap
        trimmed_data["spillPath"] = strip_long_path(spill_file)
        for sec in sections:
            trimmed_data[sec] = {
                bucket: list((data[sec].get(bucket) or [])[:per_bucket_cap])
                for bucket in ("added", "removed", "changed")
            }
        return {"ok": True, "verb": verb, "data": trimmed_data}

    lo, hi = 0, max_len
    best_payload = _build_trimmed(0)
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _build_trimmed(mid)
        size = len(json.dumps(cand, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size <= max_bytes:
            best_payload = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best_payload
