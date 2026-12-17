"""BOM / Memorial de Materiais parser (&CR-E-LB 7002) and cross-project auditor."""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Dict, List, Optional, Set, Tuple

import pymupdf

from .extractors import read_xlsx_sheets
from .paths import long_path, strip_long_path

# Pattern for extracting structured items from PDF Memorial 7002 fallback
PDF_ITEM_RE = re.compile(
    r"(?m)^(\d+)\s*\n(Elétrica|Instrumentação|Automação|Incêndio|Civil|Mecânica|Geral|Telecom|SPDA)\s*\n([A-Z0-9\-\./\(\)]+)\s*\n(.+?)(?=\n\d+\s*\n(?:Elétrica|Instrumentação|Automação|Incêndio|Civil|Mecânica|Geral|Telecom|SPDA)\s*\n|\Z)",
    re.S,
)


def parse_memorial(path: str) -> Dict[str, Any]:
    """Parse Memorial Descrição de Materiais (&CR-E-LB 7002) from .xlsm/.xlsx (preferred) or .pdf."""
    ext = os.path.splitext(path)[1].lower()
    items: List[Dict[str, Any]] = []
    source_type = ext.lstrip(".")

    if ext in (".xlsx", ".xlsm"):
        sheets = read_xlsx_sheets(path)
        for sname, rows in sheets:
            if sname.strip().upper() == "CAPA":
                continue
            header_idx = None
            col_map: Dict[str, int] = {}
            for rnum, vals in rows:
                joined = " ".join(vals).upper()
                if "CÓD. ENG." in joined or "COD. ENG." in joined or ("DESCRI" in joined and "AGRUPAMENTO" in joined):
                    header_idx = rnum
                    for idx, h in enumerate(vals):
                        hu = h.strip().upper()
                        if "ÍTEM" in hu or hu == "ITEM":
                            col_map["item"] = idx
                        elif "AGRUPAMENTO" in hu or "DISCIPLINA" in hu:
                            col_map["disciplina"] = idx
                        elif "CÓD. ENG" in hu or "COD. ENG" in hu:
                            col_map["codigo"] = idx
                        elif "DESCRI" in hu and "descricao" not in col_map:
                            col_map["descricao"] = idx
                        elif "CÓD_VK" in hu or "COD_VK" in hu:
                            col_map["cod_vk"] = idx
                    continue
                if header_idx is None:
                    continue
                idx_cod = col_map.get("codigo", 2)
                idx_desc = col_map.get("descricao", 3)
                idx_item = col_map.get("item", 0)
                idx_disc = col_map.get("disciplina", 1)
                if len(vals) <= idx_cod:
                    continue
                codigo = vals[idx_cod].strip()
                if not codigo or codigo.upper() in ("CÓD. ENG.", "COD. ENG."):
                    continue
                item_num = vals[idx_item].strip() if len(vals) > idx_item else ""
                if item_num and not re.match(r"^\d+$", item_num):
                    continue
                desc = vals[idx_desc].strip().replace("\n", " ") if len(vals) > idx_desc else ""
                disc = vals[idx_disc].strip() if len(vals) > idx_disc else ""
                items.append(
                    {
                        "item": int(item_num) if item_num.isdigit() else len(items) + 1,
                        "disciplina": disc,
                        "codigo": codigo,
                        "descricao": re.sub(r"\s+", " ", desc),
                        "sheet": sname,
                        "row": rnum,
                    }
                )
    elif ext == ".pdf":
        doc = pymupdf.open(long_path(path))
        try:
            for pno, page in enumerate(doc):
                txt = page.get_text("text") or ""
                for m in PDF_ITEM_RE.finditer(txt):
                    desc = re.sub(r"\s+", " ", m.group(4)).strip()
                    # Trim footer boilerplate if present
                    desc = re.split(r"\bLinde\s+Project\b|\bSub-Project\b|\bForm:\b", desc)[0].strip()
                    items.append(
                        {
                            "item": int(m.group(1)),
                            "disciplina": m.group(2).strip(),
                            "codigo": m.group(3).strip(),
                            "descricao": desc,
                            "page": pno + 1,
                        }
                    )
        finally:
            doc.close()
    else:
        raise ValueError(f"Unsupported memorial format: {ext}")

    # Build code index & detect duplicate codes inside the memorial itself
    by_code: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        by_code.setdefault(it["codigo"].upper(), []).append(it)
    dup_codes = {k: len(v) for k, v in by_code.items() if len(v) > 1}

    return {
        "source": os.path.abspath(path),
        "sourceType": source_type,
        "totalItems": len(items),
        "uniqueCodes": len(by_code),
        "duplicateCodesInMemorial": dup_codes,
        "items": items,
    }


DITTO_TOKENS: Set[str] = {'"', '""', "”", "“", "''"}

BOILERPLATE_TOKENS: Set[str] = {
    "IFC",
    "IFQ",
    "ISSUE",
    "GRAND TOTAL",
    "TOTAL",
    "SUBTOTAL",
    "-",
    "---",
    "N/A",
    "NA",
    "TBD",
    "REV",
    "SHEET",
    "0",
    "COD. ENG.",
    "CÓD. ENG.",
    "COD.ENG.",
    "COD. ENG",
    "CÓD. ENG",
}

SCOPE_LABEL_RE = re.compile(
    r"\b(?:BY\s+SKID\s+SUPPLIER|SITE\s+CONSTRUCTOR|SITE\s+CONTRACTOR|BY\s+PANEL\s+SUPPLIER|"
    r"INSTRUMENT\s+SUPPLIER|CLIENT|BY\s+VENDOR|LINDE|ARAUCO)\b",
    re.IGNORECASE,
)


CONSOLIDATED_SHEET_RE = re.compile(
    r"(?:LC[_\s-]*PLANILHADA|CONSOLIDADO|RESUMO[_\s-]*GERAL)",
    re.IGNORECASE,
)

_FAMILY_RULES: List[Tuple[str, re.Pattern[str]]] = [
    ("Conduletes", re.compile(r"\bcondulet", re.IGNORECASE)),
    ("Caixas e Prensa-cabos", re.compile(r"prensa[-\s]?cabo|cable\s*gland|\bcaixa\b|junction\s*box", re.IGNORECASE)),
    ("Suportes e Abraçadeiras", re.compile(r"suporte|abra[çc]adeir|\bclamp\b|\bbracket\b|chumbador|tirante|cantoneira|m[ãa]o\s*francesa", re.IGNORECASE)),
    ("Leitos e Eletrocalhas", re.compile(r"\bleito\b|eletrocalha|perfilado|bandeja|cable\s*tray", re.IGNORECASE)),
    ("Conexões / Uniões / Buchas", re.compile(r"uni[ãa]o|bucha|\bluva\b|cotovelo|curva|niple|nipple|redu[çc][ãa]o|tamp[ãa]o|conex[ãa]o|adaptador|conector|\bterminal\b", re.IGNORECASE)),
    ("Eletrodutos", re.compile(r"eletroduto|conduit|sealtubo|tubo\s+flex[ií]vel", re.IGNORECASE)),
    ("Cabos e Condutores", re.compile(r"\bcabo|\bfio\b|condutor|\bcable\b|fibra\s+[oó]ptica", re.IGNORECASE)),
    ("Aterramento / SPDA", re.compile(r"aterramento|\bspda\b|haste\s+terra|cordoalha|para[-\s]?raio|malha\s+terra|\bground\b", re.IGNORECASE)),
    ("Iluminação / Tomadas", re.compile(r"ilumina[çc][ãa]o|lumin[aá]ria|tomada|projetor|l[âa]mpada|plugue|receptacle", re.IGNORECASE)),
    ("Instrumentos / Válvulas", re.compile(r"instrument|v[áa]lvula|\bvalve\b|transmissor|man[ôo]metro|term[ôo]metro|sensor|pressostato|termostato|chave\s+n[ií]vel", re.IGNORECASE)),
]


def classify_material_family(descricao: str) -> str:
    """Classify a Memorial item description into a canonical PT-BR material family."""
    txt = (descricao or "").strip()
    if not txt:
        return "Outros"
    for family, pat in _FAMILY_RULES:
        if pat.search(txt):
            return family
    return "Outros"


def _extract_lc_codes_from_xlsx(path: str) -> Tuple[Dict[str, int], Dict[str, List[str]], Dict[str, int]]:
    """Extract engineering material/cable codes and scope labels from &CR-J-LC / &CR-E-LC spreadsheets."""
    code_counts: Dict[str, int] = {}
    code_samples: Dict[str, List[str]] = {}
    scope_labels: Dict[str, int] = {}
    sheets = read_xlsx_sheets(path)

    active_sheets = [
        (sn, rw) for sn, rw in sheets
        if not sn.upper().startswith(("TEMPLATE", "SHEET11", "SHEET12"))
    ]
    consolidated = [(sn, rw) for sn, rw in active_sheets if CONSOLIDATED_SHEET_RE.search(sn)]
    sheets_to_scan = consolidated if consolidated else active_sheets

    seen_sheet_rows: Set[Tuple[str, int]] = set()
    for sname, rows in sheets_to_scan:
        cod_cols: List[int] = []
        tag_col: Optional[int] = None
        last_code_per_col: Dict[int, str] = {}
        for rnum, vals in rows:
            if rnum > 0:
                sr_key = (sname, rnum)
                if sr_key in seen_sheet_rows:
                    continue
                seen_sheet_rows.add(sr_key)
            joined = " ".join(vals).upper()
            if "COD. ENG" in joined or "CÓD. ENG" in joined or "COD.ENG" in joined:
                cod_cols = [
                    i for i, h in enumerate(vals)
                    if any(k in h.upper() for k in ("COD. ENG", "CÓD. ENG", "COD.ENG"))
                ]
                tag_col = None
                for i, h in enumerate(vals):
                    if h.strip().upper() == "TAG":
                        tag_col = i
                        break
                last_code_per_col.clear()
                continue
            if not cod_cols:
                continue
            tag = vals[tag_col].strip() if (tag_col is not None and tag_col < len(vals)) else ""
            for ci in cod_cols:
                if ci >= len(vals):
                    continue
                raw = vals[ci].strip()
                if not raw:
                    continue
                # Sometimes cell has "CODE\nLENGTH\nBOBINA" — first token/line is the eng code
                first_line = raw.splitlines()[0].strip()
                if first_line in DITTO_TOKENS:
                    resolved = last_code_per_col.get(ci)
                    if not resolved:
                        continue
                    code = resolved
                else:
                    code = re.sub(r"\s+", " ", first_line).upper()

                if (
                    not code
                    or code in BOILERPLATE_TOKENS
                    or re.match(r"^-+$", code)
                    or re.match(r"^\d+(?:[.,]\d+)?$", code)
                    or re.match(r"^(?:REV\.?\s*\d+|SHEET\s*\d+)$", code)
                ):
                    last_code_per_col.pop(ci, None)
                    continue

                if SCOPE_LABEL_RE.search(code):
                    last_code_per_col[ci] = code
                    scope_labels[code] = scope_labels.get(code, 0) + 1
                    continue

                last_code_per_col[ci] = code
                code_counts[code] = code_counts.get(code, 0) + 1
                if tag and len(code_samples.get(code, [])) < 5:
                    code_samples.setdefault(code, [])
                    if tag not in code_samples[code]:
                        code_samples[code].append(tag)
    return code_counts, code_samples, scope_labels


def _canon_doc_key(doc_code: Optional[str], rel_path: str) -> str:
    if doc_code and doc_code.strip():
        return re.sub(r"\s+", " ", doc_code.strip()).upper()
    return rel_path


def audit_bom(
    conn: sqlite3.Connection,
    memorial_path: str,
    *,
    scope: Optional[str] = None,
    latest_only: bool = True,
) -> Dict[str, Any]:
    """Cross-audit Memorial (&CR-E-LB 7002) against indexed project files (especially instrumentation LCs & PDFs)."""
    parsed = parse_memorial(memorial_path)
    catalog: Dict[str, Dict[str, Any]] = {}
    for it in parsed["items"]:
        code_u = it["codigo"].upper()
        if code_u not in catalog:
            catalog[code_u] = it

    proj_dir = conn.execute("SELECT value FROM meta WHERE key='project_dir'").fetchone()["value"]
    memorial_abs_low = os.path.abspath(memorial_path).lower()

    where = ["1=1"]
    params: List[Any] = []
    if latest_only:
        where.append("is_latest = 1")
    if scope:
        where.append("LOWER(rel_path) LIKE ?")
        params.append(f"%{scope.lower()}%")

    files = conn.execute(
        f"SELECT id, rel_path, ext, sha256, doc_code, rev FROM files WHERE {' AND '.join(where)} ORDER BY rel_path",
        params,
    ).fetchall()

    # 1. Structured extraction from LC/BOM spreadsheets in scope (deduplicated by doc_code)
    lc_codes: Dict[str, Dict[str, Any]] = {}
    all_scope_labels: Dict[str, int] = {}
    scanned_xlsx = []
    seen_xlsx_doc_codes: Set[str] = set()
    # Prefer .xlsm over .xlsx if both exist for the same doc_code
    xlsx_candidates = sorted(
        [f for f in files if f["ext"] in (".xlsx", ".xlsm")],
        key=lambda r: (0 if r["ext"] == ".xlsm" else 1, r["rel_path"]),
    )
    for f in xlsx_candidates:
        rel = f["rel_path"]
        if os.path.abspath(os.path.join(proj_dir, rel)).lower() == memorial_abs_low:
            continue
        if "7002" in rel:
            continue
        dc_norm = re.sub(r"\s+", "", f["doc_code"].strip()).upper() if f["doc_code"] else ""
        if dc_norm:
            if dc_norm in seen_xlsx_doc_codes:
                continue
            seen_xlsx_doc_codes.add(dc_norm)
        full = os.path.join(proj_dir, rel)
        try:
            counts, samples, s_labels = _extract_lc_codes_from_xlsx(full)
            for lbl, cnt in s_labels.items():
                all_scope_labels[lbl] = all_scope_labels.get(lbl, 0) + cnt
            if counts or s_labels:
                scanned_xlsx.append(
                    {
                        "rel_path": rel,
                        "doc_code": f["doc_code"],
                        "rev": f["rev"],
                        "codesFound": len(counts),
                        "scopeLabelsFound": sum(s_labels.values()),
                    }
                )
            if counts:
                ckey = _canon_doc_key(f["doc_code"], rel)
                for code, cnt in counts.items():
                    entry = lc_codes.setdefault(code, {"occurrences": 0, "files": [], "canonDocs": set(), "sampleTags": []})
                    entry["occurrences"] += cnt
                    if rel not in entry["files"]:
                        entry["files"].append(rel)
                    entry["canonDocs"].add(ckey)
                    for t in samples.get(code, []):
                        if t not in entry["sampleTags"] and len(entry["sampleTags"]) < 6:
                            entry["sampleTags"].append(t)
        except Exception:
            continue

    # 2. Check which LC codes exist in Memorial vs MISSING from Memorial
    matched_lc: List[Dict[str, Any]] = []
    missing_from_memorial: List[Dict[str, Any]] = []
    for code, info in sorted(lc_codes.items(), key=lambda kv: -kv[1]["occurrences"]):
        if code in catalog:
            matched_lc.append(
                {
                    "codigo": code,
                    "occurrences": info["occurrences"],
                    "memorialItem": catalog[code]["item"],
                    "descricao": catalog[code]["descricao"][:120],
                    "files": info["files"],
                    "sampleTags": info["sampleTags"],
                }
            )
        else:
            missing_from_memorial.append(
                {
                    "codigo": code,
                    "occurrences": info["occurrences"],
                    "files": info["files"],
                    "sampleTags": info["sampleTags"],
                }
            )

    # 3. Scan BOTH scoped files AND all latest project files (deduplicated by canonical doc key: doc_code or rel_path)
    all_where = "WHERE is_latest = 1" if latest_only else ""
    all_files = conn.execute(
        f"SELECT rel_path, ext, sha256, doc_code FROM files {all_where} ORDER BY rel_path"
    ).fetchall()

    scoped_rels = {f["rel_path"] for f in files}
    sha_scope_canons: Dict[str, Set[str]] = {}
    sha_other_canons: Dict[str, Set[str]] = {}
    candidate_shas: Set[str] = set()

    for f in all_files:
        rel = f["rel_path"]
        if os.path.abspath(os.path.join(proj_dir, rel)).lower() == memorial_abs_low:
            continue
        if "7002" in rel:
            continue
        sha = f["sha256"]
        ckey = _canon_doc_key(f["doc_code"], rel)
        candidate_shas.add(sha)
        if rel in scoped_rels:
            sha_scope_canons.setdefault(sha, set()).add(ckey)
        else:
            sha_other_canons.setdefault(sha, set()).add(ckey)

    memorial_hits_in_scope: Dict[str, int] = {}
    scope_docs_by_code: Dict[str, Set[str]] = {}
    other_docs_by_code: Dict[str, Set[str]] = {}

    # Seed scope_docs_by_code with structured LC matches (even if row used ditto `"`)
    for code, info in lc_codes.items():
        if code in catalog:
            scope_docs_by_code.setdefault(code, set()).update(info["canonDocs"])

    if candidate_shas:
        token_re = re.compile(r"\b[A-Z][A-Z0-9\-\./\(\)]{1,20}\b")
        catalog_set = set(catalog.keys())
        sha_list = sorted(candidate_shas)
        for i in range(0, len(sha_list), 400):
            batch = sha_list[i : i + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT sha256, text FROM chunks WHERE sha256 IN ({placeholders})",
                batch,
            ).fetchall()
            for r in rows:
                seen_in_chunk = set(token_re.findall(r["text"].upper())) & catalog_set
                if not seen_in_chunk:
                    continue
                sha = r["sha256"]
                sc_keys = sha_scope_canons.get(sha)
                ot_keys = sha_other_canons.get(sha)
                for tok in seen_in_chunk:
                    if sc_keys:
                        memorial_hits_in_scope[tok] = memorial_hits_in_scope.get(tok, 0) + 1
                        scope_docs_by_code.setdefault(tok, set()).update(sc_keys)
                    if ot_keys:
                        other_docs_by_code.setdefault(tok, set()).update(ot_keys)

    dup_map = parsed["duplicateCodesInMemorial"]
    catalog_items: List[Dict[str, Any]] = []
    for code, it in catalog.items():
        sc_set = scope_docs_by_code.get(code, set())
        ot_set = other_docs_by_code.get(code, set()) - sc_set
        sc_sorted = sorted(sc_set)
        ot_sorted = sorted(ot_set)
        if sc_sorted:
            status = "USED_IN_SCOPE"
        elif ot_sorted:
            status = "USED_OTHER_SCOPE"
        else:
            status = "UNUSED"
        catalog_items.append(
            {
                "codigo": code,
                "item": it["item"],
                "disciplina": it["disciplina"],
                "family": classify_material_family(it["descricao"]),
                "descricao": it["descricao"],
                "duplicateCount": dup_map.get(code, 1),
                "scopeDocCount": len(sc_sorted),
                "scopeDocs": sc_sorted[:8],
                "otherDocCount": len(ot_sorted),
                "otherDocs": ot_sorted[:6],
                "status": status,
            }
        )

    used_other_count = sum(1 for x in catalog_items if x["status"] == "USED_OTHER_SCOPE")
    truly_unused_count = sum(1 for x in catalog_items if x["status"] == "UNUSED")
    used_in_scope_count = sum(1 for x in catalog_items if x["status"] == "USED_IN_SCOPE")

    sorted_scope_labels = dict(sorted(all_scope_labels.items(), key=lambda kv: (-kv[1], kv[0])))

    return {
        "memorial": {
            "path": strip_long_path(parsed["source"]),
            "sourceType": parsed["sourceType"],
            "totalItems": parsed["totalItems"],
            "uniqueCodes": parsed["uniqueCodes"],
            "duplicateCodesInMemorial": dup_map,
        },
        "scope": scope or "ALL (latest)",
        "scopedFilesCount": len(files),
        "scannedSpreadsheets": scanned_xlsx,
        "summary": {
            "lcCodesMatchedInMemorial": len(matched_lc),
            "lcCodesMissingFromMemorial": len(missing_from_memorial),
            "scopeLabelsDistinct": len(sorted_scope_labels),
            "scopeLabelOccurrences": sum(sorted_scope_labels.values()),
            "memorialCodesMentionedInScope": max(len(memorial_hits_in_scope), used_in_scope_count),
            "memorialCodesUnusedInScope": len(catalog) - max(len(memorial_hits_in_scope), used_in_scope_count),
            "memorialUsedInOtherScope": used_other_count,
            "memorialTrulyUnused": truly_unused_count,
        },
        "scopeLabels": sorted_scope_labels,
        "missingFromMemorial": missing_from_memorial,
        "matchedInLCs": matched_lc,
        "catalogItems": catalog_items,
        "topMemorialCodesInScope": [
            {"codigo": k, "chunkHits": v, "descricao": catalog[k]["descricao"][:100]}
            for k, v in sorted(memorial_hits_in_scope.items(), key=lambda kv: -kv[1])[:30]
        ],
    }
