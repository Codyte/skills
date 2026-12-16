"""Multi-source deterministic quantity aggregator for Cable Lists (.xlsx/.xlsm) and Typicals (.pdf SHX)."""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .bom import (
    BOILERPLATE_TOKENS,
    CONSOLIDATED_SHEET_RE,
    DITTO_TOKENS,
    SCOPE_LABEL_RE,
    classify_material_family,
)
from .extractors import read_xlsx_sheets
from .paths import long_path, strip_long_path
from .profiles import classify_doc_role, load_profile

_HEADER_COL_ALIASES = {
    "item": ("ITEM", "ÍTEM"),
    "dim": ("DIMENSÃO", "DIMENSAO"),
    "desc": ("DESCRIÇÃO", "DESCRICAO"),
    "sap": ("CODIGO SAP", "CÓDIGO SAP", "COD SAP", "CÓD SAP"),
    "codigo": ("CODIGO", "CÓDIGO", "COD. ENG", "CÓD. ENG"),
    "qtd": ("QTD. TOTAL", "QTD TOTAL", "QTD.", "QTD", "QUANTIDADE", "TOTAL"),
}


def _to_file_uri(abs_path: str, page: Optional[int] = None) -> str:
    clean = strip_long_path(os.path.abspath(abs_path))
    uri = Path(clean).as_uri()
    if page is not None and clean.lower().endswith(".pdf"):
        uri = f"{uri}#page={page}"
    return uri


def _parse_number(raw: str) -> Optional[float]:
    s = (raw or "").strip()
    if not s or s in ("-", "---", "N/A", "NA", "TBD"):
        return None
    # Strip trailing unit text if present
    m = re.match(r"^([0-9]+(?:[.,][0-9]+)*)", s)
    if not m:
        return None
    num_str = m.group(1)
    if "," in num_str and "." in num_str:
        # Assume PT-BR 1.250,50 if comma is after last dot
        if num_str.rfind(",") > num_str.rfind("."):
            num_str = num_str.replace(".", "").replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    elif "," in num_str:
        num_str = num_str.replace(",", ".")
    try:
        val = float(num_str)
        return val if val > 0 else None
    except ValueError:
        return None


def _normalize_unit(raw_unit: str) -> str:
    u = re.sub(r"\s+", " ", (raw_unit or "").strip())
    if not u:
        return ""
    low = u.lower().rstrip(".")
    if low in ("pc", "pcs", "pç", "pçs", "peca", "peça", "pecas", "peças"):
        return "Pçs"
    if low in ("un", "und", "unid", "unidade", "unidades"):
        return "Un"
    if low in ("m", "mt", "mts", "metro", "metros"):
        return "m"
    if low in ("cj", "conj", "conjunto"):
        return "Cj"
    if low in ("kg",):
        return "kg"
    return u


def _parse_qty_and_unit(raw: str) -> Tuple[Optional[float], str]:
    s = re.sub(r"\s+", " ", (raw or "").strip())
    m = re.match(r"^([0-9]+(?:[.,][0-9]+)*)\s*(.*)$", s)
    if not m:
        return None, ""
    qty = _parse_number(m.group(1))
    unit = _normalize_unit(m.group(2))
    return qty, unit


def _clean_code_token(raw: str, last_code: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Resolve ditto marks and filter boilerplate/scope tokens. Returns (resolved_code, updated_last_code)."""
    txt = (raw or "").strip()
    if not txt:
        return None, last_code
    first_line = txt.splitlines()[0].strip()
    if first_line in DITTO_TOKENS:
        if not last_code:
            return None, last_code
        code = last_code
    else:
        code = re.sub(r"\s+", " ", first_line).upper()

    if (
        not code
        or code in BOILERPLATE_TOKENS
        or re.match(r"^-+$", code)
        or re.match(r"^\d+(?:[.,]\d+)?$", code)
        or re.match(r"^(?:REV\.?\s*\d+|SHEET\s*\d+)$", code)
    ):
        return None, None

    if SCOPE_LABEL_RE.search(code):
        return None, code

    return code, code


def extract_lc_quantities_from_xlsx(
    path: str,
    *,
    doc_code: Optional[str] = None,
    rel_path: str = "",
    file_uri: str = "",
) -> List[Dict[str, Any]]:
    """Extract cable & multicable meter quantities from an LC spreadsheet with anti-double-counting."""
    sheets = read_xlsx_sheets(path)
    active_sheets = [
        (sn, rw) for sn, rw in sheets
        if not sn.upper().startswith(("TEMPLATE", "SHEET11", "SHEET12"))
    ]
    consolidated = [(sn, rw) for sn, rw in active_sheets if CONSOLIDATED_SHEET_RE.search(sn)]
    sheets_to_scan = consolidated if consolidated else active_sheets

    doc_key = (doc_code or rel_path or os.path.basename(path)).strip().upper()
    seen_single_cables: Set[Tuple[str, str]] = set()
    seen_multicables: Set[Tuple[str, str]] = set()
    # Aggregate per (codigo, scope, sheet_name)
    buckets: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    for sname, rows in sheets_to_scan:
        cols: Dict[str, int] = {}
        last_single: Optional[str] = None
        last_multi: Optional[str] = None

        for _rnum, vals in rows:
            joined = " ".join(vals).upper()
            if "COD. ENG" in joined or "CÓD. ENG" in joined or "COD.ENG" in joined:
                cols = {}
                for i, h in enumerate(vals):
                    hu = re.sub(r"\s+", " ", h.strip().upper())
                    is_multi = "MULTI" in hu
                    is_cod = any(k in hu for k in ("COD. ENG", "CÓD. ENG", "COD.ENG"))
                    if is_cod and is_multi:
                        cols.setdefault("cod_multi", i)
                    elif is_cod and not is_multi:
                        cols.setdefault("cod_single", i)
                    elif is_multi and ("TAG" in hu):
                        cols.setdefault("tag_multi", i)
                    elif is_multi and ("COMP" in hu):
                        cols.setdefault("comp_multi", i)
                    elif is_multi and ("BOBINA" in hu or "ESCOPO" in hu or "FORNEC" in hu):
                        cols.setdefault("bobina_multi", i)
                    elif is_multi and ("FORM" in hu):
                        cols.setdefault("form_multi", i)
                    elif hu == "TAG":
                        cols.setdefault("tag", i)
                    elif not is_multi and ("TAG_CABO" in hu or "TAG CABO" in hu):
                        cols.setdefault("tag_cabo", i)
                    elif not is_multi and ("COMP" in hu):
                        cols.setdefault("comp_single", i)
                    elif not is_multi and ("BOBINA" in hu or "ESCOPO" in hu or "FORNEC" in hu):
                        cols.setdefault("bobina_single", i)
                    elif not is_multi and ("FORM" in hu):
                        cols.setdefault("form_single", i)
                last_single = None
                last_multi = None
                continue

            if "cod_single" not in cols and "cod_multi" not in cols:
                continue

            def _cell(key: str) -> str:
                idx = cols.get(key)
                if idx is None or idx >= len(vals):
                    return ""
                return vals[idx].strip()

            # 1. Single cable
            if "cod_single" in cols:
                code_s, last_single = _clean_code_token(_cell("cod_single"), last_single)
                if code_s:
                    tag_cabo = _cell("tag_cabo").upper()
                    skip_dup = False
                    if tag_cabo and tag_cabo not in ("-", "---", "N/A", "NA"):
                        ck = (doc_key, tag_cabo)
                        if ck in seen_single_cables:
                            skip_dup = True
                        else:
                            seen_single_cables.add(ck)
                    if not skip_dup:
                        qty_s = _parse_number(_cell("comp_single"))
                        if qty_s is not None:
                            scope_s = (_cell("bobina_single") or "PROJETO").splitlines()[0].strip().upper()
                            if scope_s in ("-", "---", "N/A", ""):
                                scope_s = "PROJETO"
                            form_s = _cell("form_single")
                            b = buckets.setdefault(
                                (code_s, scope_s, sname),
                                {"qty": 0.0, "count": 0, "forms": set()},
                            )
                            b["qty"] += qty_s
                            b["count"] += 1
                            if form_s:
                                b["forms"].add(form_s)

            # 2. Multicable (deduplicated strictly by (doc_key, TAG_MULTI))
            if "cod_multi" in cols:
                code_m, last_multi = _clean_code_token(_cell("cod_multi"), last_multi)
                if code_m:
                    tag_multi = _cell("tag_multi").upper()
                    skip_multi = False
                    if tag_multi and tag_multi not in ("-", "---", "N/A", "NA"):
                        mk = (doc_key, tag_multi)
                        if mk in seen_multicables:
                            skip_multi = True
                        else:
                            seen_multicables.add(mk)
                    if not skip_multi:
                        qty_m = _parse_number(_cell("comp_multi"))
                        if qty_m is not None:
                            scope_m = (_cell("bobina_multi") or "PROJETO").splitlines()[0].strip().upper()
                            if scope_m in ("-", "---", "N/A", ""):
                                scope_m = "PROJETO"
                            form_m = _cell("form_multi")
                            b = buckets.setdefault(
                                (code_m, scope_m, sname),
                                {"qty": 0.0, "count": 0, "forms": set()},
                            )
                            b["qty"] += qty_m
                            b["count"] += 1
                            if form_m:
                                b["forms"].add(form_m)

    entries: List[Dict[str, Any]] = []
    for (codigo, scope_val, sname), b in sorted(buckets.items()):
        forms_str = ", ".join(sorted(b["forms"])[:3])
        cnt = b["count"]
        entries.append(
            {
                "codigo": codigo,
                "qty": round(b["qty"], 3),
                "unit": "m",
                "sourceType": "cable_list",
                "doc_code": doc_code,
                "rel_path": rel_path,
                "fileUri": file_uri,
                "location": f"{sname} ({cnt} cabos)",
                "scope": scope_val,
                "detail": f"{forms_str} · {cnt} cabos únicos" if forms_str else f"{cnt} cabos únicos",
            }
        )
    return entries


def _match_typical_header(text: str) -> Optional[str]:
    up = re.sub(r"\s+", " ", (text or "").strip().upper())
    if not up:
        return None
    if any(k in up for k in _HEADER_COL_ALIASES["sap"]):
        return "sap"
    if any(k == up or up.startswith(k) for k in _HEADER_COL_ALIASES["codigo"]) and "SAP" not in up:
        return "codigo"
    if any(k in up for k in _HEADER_COL_ALIASES["qtd"]):
        return "qtd"
    if any(k == up or k in up for k in _HEADER_COL_ALIASES["desc"]):
        return "desc"
    if any(k == up for k in _HEADER_COL_ALIASES["item"]):
        return "item"
    if any(k in up for k in _HEADER_COL_ALIASES["dim"]):
        return "dim"
    return None


def _cluster_coords(items: List[Dict[str, Any]], axis: str, tol: float = 9.0) -> List[List[Dict[str, Any]]]:
    if not items:
        return []
    ordered = sorted(items, key=lambda a: a[axis])
    clusters: List[List[Dict[str, Any]]] = [[ordered[0]]]
    anchor = ordered[0][axis]
    for it in ordered[1:]:
        if abs(it[axis] - anchor) <= tol:
            clusters[-1].append(it)
        else:
            clusters.append([it])
            anchor = it[axis]
    return clusters


def extract_typical_quantities_from_annots(
    annots: List[Dict[str, Any]],
    *,
    page: int,
    page_title: str = "",
    doc_code: Optional[str] = None,
    rel_path: str = "",
    file_uri: str = "",
) -> List[Dict[str, Any]]:
    """Parse rotated (90°) or horizontal material quantity tables from SHX pdf_annot items on one page."""
    parsed: List[Dict[str, Any]] = []
    seen_pos: Set[Tuple[str, int, int]] = set()

    for a in annots:
        txt = re.sub(r"\s+", " ", (a.get("text") or "").strip())
        bbox_str = a.get("bbox") or ""
        if not txt or not bbox_str:
            continue
        try:
            x0, y0, x1, y1 = [float(v) for v in bbox_str.split(",")]
        except ValueError:
            continue
        cx = (x0 + x1) / 2.0
        cy = (y0 + y1) / 2.0
        dedup_k = (txt, round(cx / 10.0), round(cy / 10.0))
        if dedup_k in seen_pos:
            continue
        seen_pos.add(dedup_k)
        parsed.append({"text": txt, "cx": cx, "cy": cy, "bbox": bbox_str, "role": _match_typical_header(txt)})

    if not parsed:
        return []

    # Try rotated table first (headers share narrow x-band, spread along y)
    # Then fallback to horizontal table (headers share narrow y-band, spread along x)
    extracted: List[Dict[str, Any]] = []
    for row_axis, col_axis in (("cx", "cy"), ("cy", "cx")):
        hdr_candidates = [p for p in parsed if p["role"] is not None]
        clusters = _cluster_coords(hdr_candidates, row_axis, tol=14.0)
        best_hdr_cluster: Optional[List[Dict[str, Any]]] = None
        for cl in clusters:
            roles = {c["role"] for c in cl}
            if "codigo" in roles and "qtd" in roles:
                # Ensure header cells are actually spread along col_axis (not stacked on top of each other)
                spread = max(c[col_axis] for c in cl) - min(c[col_axis] for c in cl)
                if spread > 15.0:
                    best_hdr_cluster = cl
                    break
        if not best_hdr_cluster:
            continue

        hdr_pos = sum(c[row_axis] for c in best_hdr_cluster) / len(best_hdr_cluster)
        col_anchors: Dict[str, float] = {}
        for c in best_hdr_cluster:
            if c["role"] and c["role"] not in col_anchors:
                col_anchors[c["role"]] = c[col_axis]

        # Collect data annots on either side of header band (skip header band itself)
        data_items = [p for p in parsed if abs(p[row_axis] - hdr_pos) > 10.0]
        # Prefer the side that actually has rows; if rows exist on only one side, keep them
        pos_side = [p for p in data_items if p[row_axis] > hdr_pos + 10.0]
        neg_side = [p for p in data_items if p[row_axis] < hdr_pos - 10.0]
        target_items = pos_side if len(pos_side) >= len(neg_side) else neg_side

        row_clusters = _cluster_coords(target_items, row_axis, tol=8.5)
        for rc in row_clusters:
            row_map: Dict[str, str] = {}
            code_bbox: Optional[str] = None
            for cell in rc:
                best_col = min(col_anchors.keys(), key=lambda cname: abs(cell[col_axis] - col_anchors[cname]))
                if abs(cell[col_axis] - col_anchors[best_col]) <= 80.0:
                    row_map[best_col] = (row_map[best_col] + " " + cell["text"]).strip() if best_col in row_map else cell["text"]
                    if best_col == "codigo" and code_bbox is None:
                        code_bbox = cell["bbox"]

            raw_code = (row_map.get("codigo") or "").strip().upper()
            raw_qtd = (row_map.get("qtd") or "").strip()
            if not raw_code or not raw_qtd:
                continue
            if raw_code in BOILERPLATE_TOKENS or _match_typical_header(raw_code) == "codigo":
                continue
            if SCOPE_LABEL_RE.search(raw_code):
                continue

            qty, unit = _parse_qty_and_unit(raw_qtd)
            if qty is None:
                continue

            sap = (row_map.get("sap") or "").strip()
            desc = (row_map.get("desc") or "").strip()
            detail_parts = [p for p in (page_title, f"SAP {sap}" if sap else "", desc) if p]
            extracted.append(
                {
                    "codigo": raw_code,
                    "qty": round(qty, 3),
                    "unit": unit or "Pçs",
                    "sourceType": "typical_pdf",
                    "doc_code": doc_code,
                    "rel_path": rel_path,
                    "fileUri": file_uri,
                    "location": f"p.{page}",
                    "page": page,
                    "bbox": code_bbox,
                    "scope": "PROJETO",
                    "detail": " · ".join(detail_parts)[:160],
                    "_desc": desc,
                }
            )
        if extracted:
            break

    return extracted


SUMMARY_QUANT_SHEET_RE = re.compile(
    r"\b(?:TOTAL|RESUMO|GERAL|CONSOLIDADO)\b",
    re.IGNORECASE,
)

_SYNTH_STOP_WORDS = {"DE", "DO", "DA", "DOS", "DAS", "COM", "PARA", "EM", "POR", "NO", "NA", "TIPO", "MM", "A", "E", "O"}


def _ascii_upper(txt: str) -> str:
    norm = unicodedata.normalize("NFKD", txt or "")
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).upper()


def _clean_dim_token(val: str) -> str:
    s = _ascii_upper(val).strip()
    s = re.sub(r"(?:MM|CM|POL|\"|')", "", s)
    s = re.sub(r"[^A-Z0-9]+", "", s)
    return s


def _synthesize_quant_code(desc: str, largura: str = "", altura: str = "") -> str:
    """Build a deterministic <=28-char engineering code from description + dimensions."""
    up = _ascii_upper(desc)
    tokens = [t for t in re.findall(r"[A-Z0-9]+", up) if t not in _SYNTH_STOP_WORDS]
    if not tokens:
        tokens = ["ITEM"]

    l_tok = _clean_dim_token(largura)
    a_tok = _clean_dim_token(altura)
    dim_suffix = f"{l_tok}X{a_tok}" if (l_tok and a_tok) else (l_tok or a_tok)
    if dim_suffix and dim_suffix in "-".join(tokens):
        dim_suffix = ""

    # Shorten common directional words for crisp codes (e.g. HORIZONTAL 45 -> H45)
    compact: List[str] = []
    i = 0
    while i < len(tokens) and len(compact) < 3:
        tok = tokens[i]
        if tok == "HORIZONTAL" and i + 1 < len(tokens) and tokens[i + 1].isdigit():
            compact.append(f"H{tokens[i + 1]}")
            i += 2
            continue
        if tok == "VERTICAL" and i + 1 < len(tokens) and tokens[i + 1].isdigit():
            compact.append(f"V{tokens[i + 1]}")
            i += 2
            continue
        compact.append(tok)
        i += 1

    base = "-".join(compact)
    if dim_suffix:
        max_base = max(4, 28 - len(dim_suffix) - 1)
        base = base[:max_base].rstrip("-")
        return f"{base}-{dim_suffix}"[:28]
    return base[:28]


def extract_quant_xlsx_quantities(
    path: str,
    *,
    doc_code: Optional[str] = None,
    rel_path: str = "",
    file_uri: str = "",
) -> List[Dict[str, Any]]:
    """Extract quantities from generic quantification spreadsheets (Leitos, Eletrocalhas, etc.)."""
    sheets = read_xlsx_sheets(path)
    active_sheets = [
        (sn, rw) for sn, rw in sheets
        if not sn.upper().startswith(("TEMPLATE", "SHEET11", "SHEET12"))
    ]

    # Detect sheets that have a header row with DESCRI and QTD
    parsed_sheets: List[Tuple[str, List[Tuple[int, List[str]]], Dict[str, int], int, bool]] = []
    for sname, rows in active_sheets:
        for rnum, vals in rows:
            joined = " ".join(vals).upper()
            if "DESCRI" in joined and ("QTD" in joined or "QUANT" in joined):
                cols: Dict[str, int] = {}
                for i, h in enumerate(vals):
                    hu = re.sub(r"\s+", " ", h.strip().upper())
                    if "DESCRI" in hu:
                        cols.setdefault("desc", i)
                    elif "QTD" in hu or "QUANT" in hu:
                        cols.setdefault("qtd", i)
                    elif hu in ("ITEM", "ÍTEM") or (hu.startswith("COD") and "DESCRI" not in hu):
                        cols.setdefault("item", i)
                    elif "LARG" in hu or "WIDTH" in hu:
                        cols.setdefault("largura", i)
                    elif "ALT" in hu or "HEIGHT" in hu:
                        cols.setdefault("altura", i)
                    elif hu in ("UND", "UNID", "UN", "UN.", "UNIT", "UNIDADE"):
                        cols.setdefault("und", i)
                    elif any(k in hu for k in ("FORNEC", "SUPPLIER", "ESCOPO", "BOBINA")):
                        cols.setdefault("fornecedor", i)
                if "desc" in cols and "qtd" in cols:
                    is_summary = bool(SUMMARY_QUANT_SHEET_RE.search(sname))
                    parsed_sheets.append((sname, rows, cols, rnum, is_summary))
                break

    if not parsed_sheets:
        return []

    area_sheets = [s for s in parsed_sheets if not s[4]]
    sheets_to_scan = area_sheets if area_sheets else parsed_sheets

    doc_lbl = doc_code or os.path.basename(rel_path or path)
    entries: List[Dict[str, Any]] = []

    for sname, rows, cols, hdr_rnum, _ in sheets_to_scan:
        for rnum, vals in rows:
            if rnum <= hdr_rnum:
                continue

            def _cell(k: str) -> str:
                idx = cols.get(k)
                if idx is None or idx >= len(vals):
                    return ""
                return vals[idx].strip()

            desc = _cell("desc")
            if not desc:
                continue
            desc_up = desc.upper()
            if desc_up in BOILERPLATE_TOKENS or desc_up.startswith(("TOTAL", "SUBTOTAL")):
                continue

            qty = _parse_number(_cell("qtd"))
            if qty is None:
                continue

            item_raw = _cell("item")
            largura = _cell("largura")
            altura = _cell("altura")
            if item_raw and re.search(r"[A-Za-z]", item_raw) and item_raw.upper() not in BOILERPLATE_TOKENS:
                codigo = re.sub(r"\s+", "-", item_raw.upper())[:28]
            else:
                codigo = _synthesize_quant_code(desc, largura, altura)

            unit = _normalize_unit(_cell("und")) or "un"
            scope_raw = _cell("fornecedor").splitlines()[0].strip().upper() if _cell("fornecedor") else ""
            scope_val = scope_raw if scope_raw and scope_raw not in ("-", "---", "N/A", "NA") else "PROJETO"

            dim_str = f"{largura}x{altura}" if (largura and altura) else (largura or altura)
            detail = f"{dim_str} · {desc[:90]}" if dim_str else desc[:90]

            entries.append(
                {
                    "codigo": codigo,
                    "qty": round(qty, 3),
                    "unit": unit,
                    "sourceType": "quant_xlsx",
                    "doc_code": doc_lbl,
                    "rel_path": rel_path,
                    "fileUri": file_uri,
                    "location": f"Aba {sname} (R{rnum})",
                    "scope": scope_val,
                    "detail": detail,
                    "_desc": desc,
                }
            )

    return entries


def aggregate_quantities(
    conn: sqlite3.Connection,
    memorial_items: List[Dict[str, Any]],
    missing_lc_codes: Any,
    *,
    profile_name: str = "auto",
    scope: Optional[str] = None,
    latest_only: bool = True,
) -> List[Dict[str, Any]]:
    """Aggregate deterministic quantities from LC spreadsheets, quant XLSX, and ZH typical PDFs."""
    profile = load_profile(profile_name, conn)
    meta_row = conn.execute("SELECT value FROM meta WHERE key='project_dir'").fetchone()
    proj_dir = strip_long_path(meta_row["value"]) if meta_row and meta_row["value"] else os.getcwd()

    where = ["1=1"]
    params: List[Any] = []
    if latest_only:
        where.append("is_latest = 1")
    if scope:
        where.append("LOWER(rel_path) LIKE ?")
        params.append(f"%{scope.lower()}%")

    scoped_files = conn.execute(
        f"SELECT rel_path, ext, sha256, doc_code FROM files WHERE {' AND '.join(where)} ORDER BY rel_path",
        params,
    ).fetchall()

    # Deduplicate files by canonical doc key per role (prefer .xlsm > .xlsx, .pdf for typicals)
    seen_lc_docs: Set[str] = set()
    seen_quant_docs: Set[str] = set()
    seen_typ_docs: Set[str] = set()
    source_a_rels: Set[str] = set()
    all_entries: List[Dict[str, Any]] = []

    lc_files = sorted(
        [f for f in scoped_files if f["ext"] in (".xlsx", ".xlsm")],
        key=lambda r: (0 if r["ext"] == ".xlsm" else 1, r["rel_path"]),
    )
    for f in lc_files:
        rp = f["rel_path"]
        if "7002" in rp:
            continue
        if classify_doc_role(rp, f["doc_code"], f["ext"], profile) != "cable_list":
            continue
        ckey = re.sub(r"\s+", "", f["doc_code"].strip()).upper() if f["doc_code"] else rp
        if ckey in seen_lc_docs:
            continue
        seen_lc_docs.add(ckey)
        source_a_rels.add(rp)
        full = os.path.join(proj_dir, rp)
        if not os.path.exists(long_path(full)):
            continue
        try:
            all_entries.extend(
                extract_lc_quantities_from_xlsx(
                    full,
                    doc_code=f["doc_code"],
                    rel_path=rp,
                    file_uri=_to_file_uri(full),
                )
            )
        except Exception:
            continue

    # Source C — Quantification Spreadsheets (Leitos, Eletrocalhas, etc.)
    for f in lc_files:
        rp = f["rel_path"]
        if "7002" in rp or rp in source_a_rels:
            continue
        role = classify_doc_role(rp, f["doc_code"], f["ext"], profile)
        if role in ("cable_list", "catalog"):
            continue
        ckey = re.sub(r"\s+", "", f["doc_code"].strip()).upper() if f["doc_code"] else rp
        if ckey in seen_quant_docs:
            continue
        seen_quant_docs.add(ckey)
        full = os.path.join(proj_dir, rp)
        if not os.path.exists(long_path(full)):
            continue
        try:
            all_entries.extend(
                extract_quant_xlsx_quantities(
                    full,
                    doc_code=f["doc_code"],
                    rel_path=rp,
                    file_uri=_to_file_uri(full),
                )
            )
        except Exception:
            continue

    typ_pdfs = [
        f for f in scoped_files
        if f["ext"] == ".pdf" and classify_doc_role(f["rel_path"], f["doc_code"], f["ext"], profile) == "typical"
    ]
    for f in typ_pdfs:
        rp = f["rel_path"]
        ckey = re.sub(r"\s+", "", f["doc_code"].strip()).upper() if f["doc_code"] else rp
        if ckey in seen_typ_docs:
            continue
        seen_typ_docs.add(ckey)
        full = os.path.join(proj_dir, rp)

        # Load pdf_annot + pdf_text chunks for this PDF from SQLite
        rows = conn.execute(
            "SELECT kind, page, bbox, text FROM chunks WHERE sha256 = ? AND kind IN ('pdf_annot', 'pdf_text')",
            (f["sha256"],),
        ).fetchall()
        annots_by_page: Dict[int, List[Dict[str, Any]]] = {}
        title_by_page: Dict[int, str] = {}
        for r in rows:
            pno = int(r["page"] or 1)
            txt = (r["text"] or "").strip()
            if r["kind"] == "pdf_annot":
                annots_by_page.setdefault(pno, []).append({"bbox": r["bbox"], "text": txt})
                if "TÍPICO" in txt.upper() or "TIPICO" in txt.upper():
                    title_by_page.setdefault(pno, txt)
            elif r["kind"] == "pdf_text" and pno not in title_by_page:
                for line in txt.splitlines():
                    if "TÍPICO" in line.upper() or "TIPICO" in line.upper():
                        title_by_page[pno] = line.strip()
                        break

        for pno, p_annots in sorted(annots_by_page.items()):
            all_entries.extend(
                extract_typical_quantities_from_annots(
                    p_annots,
                    page=pno,
                    page_title=title_by_page.get(pno, ""),
                    doc_code=f["doc_code"],
                    rel_path=rp,
                    file_uri=_to_file_uri(full, page=pno),
                )
            )

    # Index memorial items by canonical codigo
    mem_by_code: Dict[str, Dict[str, Any]] = {}
    for it in memorial_items:
        cu = (it.get("codigo") or "").strip().upper()
        if cu and cu not in mem_by_code:
            mem_by_code[cu] = it

    missing_set: Set[str] = set()
    for mc in (missing_lc_codes or []):
        if isinstance(mc, dict):
            cu = (mc.get("codigo") or "").strip().upper()
        else:
            cu = str(mc).strip().upper()
        if cu:
            missing_set.add(cu)

    # Group extracted entries by canonical codigo
    entries_by_code: Dict[str, List[Dict[str, Any]]] = {}
    for e in all_entries:
        entries_by_code.setdefault(e["codigo"].upper(), []).append(e)

    all_codes = sorted(set(mem_by_code.keys()) | set(entries_by_code.keys()) | missing_set)
    quantified_bom: List[Dict[str, Any]] = []

    for code in all_codes:
        mem = mem_by_code.get(code)
        in_mem = mem is not None
        raw_sources = entries_by_code.get(code, [])

        # Determine primary unit (unit with highest total quantity)
        unit_totals: Dict[str, float] = {}
        for s in raw_sources:
            u = s.get("unit") or ""
            unit_totals[u] = unit_totals.get(u, 0.0) + float(s.get("qty", 0.0))

        primary_unit = ""
        total_qty = 0.0
        if unit_totals:
            primary_unit = max(unit_totals.items(), key=lambda kv: (kv[1], kv[0]))[0]
            total_qty = round(unit_totals[primary_unit], 3)

        qty_by_scope: Dict[str, float] = {}
        unique_source_docs: Set[str] = set()
        clean_sources: List[Dict[str, Any]] = []
        inferred_desc = ""
        has_lc = False
        has_typ = False

        for s in raw_sources:
            if s.get("sourceType") == "cable_list":
                has_lc = True
            elif s.get("sourceType") == "typical_pdf":
                has_typ = True
            if not inferred_desc:
                inferred_desc = s.get("_desc") or s.get("detail") or ""
            if (s.get("unit") or "") == primary_unit:
                sc = s.get("scope") or "PROJETO"
                qty_by_scope[sc] = round(qty_by_scope.get(sc, 0.0) + float(s.get("qty", 0.0)), 3)
            unique_source_docs.add(s.get("doc_code") or s.get("rel_path") or "")
            clean_sources.append({k: v for k, v in s.items() if k != "_desc"})

        if in_mem:
            item_num = mem.get("item")
            agrupamento = mem.get("disciplina") or ""
            descricao = mem.get("descricao") or ""
            family = mem.get("family") or classify_material_family(descricao)
            has_doc_usage = (mem.get("scopeDocCount", 0) > 0) or (mem.get("otherDocCount", 0) > 0)
        else:
            item_num = None
            has_quant = any(s.get("sourceType") == "quant_xlsx" for s in raw_sources)
            agrupamento = (
                "Instrumentação (LC)" if has_lc
                else ("Instrumentação (Típico)" if has_typ
                      else ("Quantificação (Planilha)" if has_quant else "Instrumentação"))
            )
            descricao = inferred_desc or "Código identificado em listas/típicos sem cadastro no Memorial"
            family = classify_material_family(descricao)
            has_doc_usage = code in missing_set

        if total_qty > 0 and in_mem:
            status = "QUANTIFICADO"
        elif total_qty > 0 and not in_mem:
            status = "QUANTIFICADO_SEM_MEMORIAL"
        elif has_doc_usage:
            status = "USO_SEM_QTD"
        else:
            status = "SEM_OCORRENCIA"

        quantified_bom.append(
            {
                "item": item_num,
                "agrupamento": agrupamento,
                "codigo": code,
                "descricao": descricao,
                "inMemorial": in_mem,
                "family": family,
                "totalQty": total_qty,
                "unit": primary_unit,
                "qtyByScope": dict(sorted(qty_by_scope.items(), key=lambda kv: (-kv[1], kv[0]))),
                "sourceCount": len([x for x in unique_source_docs if x]),
                "sources": clean_sources,
                "crops": [],
                "status": status,
            }
        )

    status_rank = {
        "QUANTIFICADO": 0,
        "QUANTIFICADO_SEM_MEMORIAL": 0,
        "USO_SEM_QTD": 1,
        "SEM_OCORRENCIA": 2,
    }
    quantified_bom.sort(
        key=lambda r: (
            status_rank.get(r["status"], 9),
            -float(r["totalQty"]),
            int(r["item"]) if r["item"] is not None else 999999,
            r["codigo"],
        )
    )
    return quantified_bom


_CABLE_TAG_SKIP = {
    "SPARE", "RESERVA", "FUTURO", "TBD", "N/A", "NA", "NONE", "TOTAL", "SUBTOTAL", "ITEM", "POWER",
}
_INST_CABLE_CELL_RE = re.compile(
    r"\b(?:CFO|MCE|MCS|MCBP)(?:\([^)]+\))?-[A-Z0-9\-]{2,28}\b",
    re.IGNORECASE,
)


def _is_valid_cable_tag(raw: str) -> Optional[str]:
    t = re.sub(r"\s+", " ", (raw or "").strip()).upper()
    if len(t) < 3 or len(t) > 32:
        return None
    if t in _CABLE_TAG_SKIP or t in BOILERPLATE_TOKENS or t in DITTO_TOKENS:
        return None
    if re.match(r"^(?:REV\.?\s*\d+|SHEET\s*\d+|FOLHA\s*\d+|\d+(?:[.,]\d+)?)$", t):
        return None
    if not (re.search(r"[A-Z]", t) and re.search(r"\d", t)):
        return None
    return t


def extract_cable_tag_catalog(
    conn: sqlite3.Connection,
    proj_dir: str,
    *,
    profile_name: str = "auto",
    scope: Optional[str] = None,
    latest_only: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Extract authoritative TAG_CABO / circuit catalog from latest Cable Lists (.xlsx/.xlsm)."""
    profile = load_profile(profile_name)
    where = ["ext IN ('.xlsx', '.xlsm')"]
    params: List[Any] = []
    if latest_only:
        where.append("is_latest = 1")
    if scope and scope != "ALL":
        where.append("LOWER(rel_path) LIKE ?")
        params.append(f"%{scope.lower()}%")

    rows_db = conn.execute(
        f"SELECT rel_path, doc_code FROM files WHERE {' AND '.join(where)} ORDER BY rel_path",
        params,
    ).fetchall()

    catalog: Dict[str, Dict[str, Any]] = {}
    seen_meters: Set[Tuple[str, str]] = set()

    for fr in rows_db:
        rp = fr["rel_path"]
        dc = fr["doc_code"] or os.path.basename(rp)
        role = classify_doc_role(rp, os.path.splitext(rp)[1].lower(), dc, profile)
        if role != "cable_list" and not re.search(r"-LC[\s\-_]", dc or "", re.IGNORECASE):
            continue
        abs_p = strip_long_path(os.path.abspath(os.path.join(proj_dir, rp)))
        if not os.path.isfile(long_path(abs_p)):
            continue
        furi = _to_file_uri(abs_p)
        doc_key = (dc or rp).strip().upper()
        try:
            sheets = read_xlsx_sheets(abs_p)
        except Exception:
            continue

        active_sheets = [
            (sn, rw) for sn, rw in sheets
            if not sn.upper().startswith(("TEMPLATE", "FOLHA DE CAPA", "CAPA", "SHEET11", "SHEET12"))
        ]
        consolidated = [(sn, rw) for sn, rw in active_sheets if CONSOLIDATED_SHEET_RE.search(sn)]
        sheets_to_scan = consolidated if consolidated else active_sheets

        for sname, rows in sheets_to_scan:
            cols: Dict[str, int] = {}
            last_single: Optional[str] = None
            last_multi: Optional[str] = None

            for rnum, vals in rows:
                joined = " ".join(vals).upper()
                if (
                    "COD. ENG" in joined
                    or "CÓD. ENG" in joined
                    or "COD.ENG" in joined
                    or "TAG_CABO" in joined
                    or "TAG CABO" in joined
                    or re.search(r"\bCIRC\b", joined)
                ):
                    new_cols: Dict[str, int] = {}
                    for i, h in enumerate(vals):
                        hu = re.sub(r"\s+", " ", h.strip().upper())
                        is_multi = "MULTI" in hu
                        is_cod = any(k in hu for k in ("COD. ENG", "CÓD. ENG", "COD.ENG"))
                        if is_cod and is_multi:
                            new_cols.setdefault("cod_multi", i)
                        elif is_cod and not is_multi:
                            new_cols.setdefault("cod_single", i)
                        elif is_multi and ("TAG" in hu):
                            new_cols.setdefault("tag_multi", i)
                        elif is_multi and ("COMP" in hu):
                            new_cols.setdefault("comp_multi", i)
                        elif not is_multi and (
                            "TAG_CABO" in hu
                            or "TAG CABO" in hu
                            or hu in ("CIRC.", "CIRC", "CIRCUITO")
                        ):
                            new_cols.setdefault("tag_cabo", i)
                        elif not is_multi and ("COMP" in hu):
                            new_cols.setdefault("comp_single", i)
                        elif hu in ("ORIGEM", "DE", "FROM"):
                            new_cols.setdefault("origem", i)
                        elif any(k in hu for k in ("FUNÇÃO", "FUNCAO", "DESTINO", "PARA", "SERVIÇO", "SERVICO")):
                            new_cols.setdefault("funcao", i)
                    if "tag_cabo" in new_cols or "tag_multi" in new_cols:
                        cols = new_cols
                        last_single = None
                        last_multi = None
                        continue

                if "tag_cabo" not in cols and "tag_multi" not in cols:
                    continue

                def _cell(key: str) -> str:
                    idx = cols.get(key)
                    if idx is None or idx >= len(vals):
                        return ""
                    return vals[idx].strip()

                detail_parts = [p for p in (_cell("origem"), _cell("funcao")) if p]
                detail_str = re.sub(r"\s+", " ", " -> ".join(detail_parts))[:120]

                def _record(tag_raw: str, code_val: Optional[str], comp_raw: str) -> None:
                    raw_parts = [p for p in re.split(r"[\s;,]+", tag_raw or "") if p]
                    if not raw_parts:
                        return
                    qty_val = _parse_number(comp_raw) if comp_raw else None
                    loc = f"{sname}!R{rnum}"
                    for part in raw_parts:
                        tag = _is_valid_cable_tag(part)
                        if not tag:
                            continue
                        entry = catalog.setdefault(
                            tag,
                            {
                                "tag": tag,
                                "totalMeters": 0.0,
                                "cableCodes": set(),
                                "cableLists": [],
                            },
                        )
                        if code_val:
                            entry["cableCodes"].add(code_val)
                        mk = (doc_key, tag)
                        if qty_val is not None and mk not in seen_meters:
                            seen_meters.add(mk)
                            entry["totalMeters"] += qty_val
                        if not any(x["doc_code"] == dc and x["location"] == loc for x in entry["cableLists"]):
                            entry["cableLists"].append(
                                {
                                    "doc_code": dc,
                                    "rel_path": rp,
                                    "location": loc,
                                    "cableCode": code_val or "",
                                    "qty": round(qty_val, 3) if qty_val is not None else 0.0,
                                    "unit": "m" if qty_val is not None else "",
                                    "detail": detail_str,
                                    "fileUri": furi,
                                }
                            )

                if "tag_cabo" in cols:
                    code_s, last_single = (
                        _clean_code_token(_cell("cod_single"), last_single)
                        if "cod_single" in cols
                        else (None, last_single)
                    )
                    _record(_cell("tag_cabo"), code_s, _cell("comp_single"))

                if "tag_multi" in cols:
                    code_m, last_multi = (
                        _clean_code_token(_cell("cod_multi"), last_multi)
                        if "cod_multi" in cols
                        else (None, last_multi)
                    )
                    _record(_cell("tag_multi"), code_m, _cell("comp_multi"))

        # Also scan all active sheets (e.g. NETWORK, MCC-JB) for explicit instrumentation cable tags
        for sname, rows in active_sheets:
            for rnum, vals in rows:
                row_txt = " | ".join(v for v in vals if v)
                if not row_txt:
                    continue
                for m in _INST_CABLE_CELL_RE.finditer(row_txt):
                    tag = m.group(0).strip().upper()
                    if len(tag) < 5:
                        continue
                    entry = catalog.setdefault(
                        tag,
                        {
                            "tag": tag,
                            "totalMeters": 0.0,
                            "cableCodes": set(),
                            "cableLists": [],
                        },
                    )
                    loc = f"{sname}!R{rnum}"
                    if not any(x["doc_code"] == dc and x["location"] == loc for x in entry["cableLists"]):
                        entry["cableLists"].append(
                            {
                                "doc_code": dc,
                                "rel_path": rp,
                                "location": loc,
                                "cableCode": "",
                                "qty": 0.0,
                                "unit": "",
                                "detail": re.sub(r"\s+", " ", row_txt)[:120],
                                "fileUri": furi,
                            }
                        )

    return catalog
