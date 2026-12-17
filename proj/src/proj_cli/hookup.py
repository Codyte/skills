"""Instrumentation hook-up / tubing & mechanical quantity auditor + 2D hotspot builder.

Auto-discovers:
  - Pneumatic & Process Hook-Up Typicals (e.g., &CR-J-ZH 8001, &CR-J-ZH 8002)
  - Third-party Swagelok/tubing quote PDFs (e.g., 10112026_SOLO ENGENHARIA (2).pdf)
  - Project pricing/schedule Excel (e.g., &CR-A-LP 1003*Rev*.xlsx)

Produces a portable `hookupAudit` payload for `report_model.json` / `report.html`
and interactive 2D area sheets (with exact normalized bboxes) for the `Planta 2D` tab.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pymupdf

from .paths import long_path, strip_long_path

_CODE_EQ = {
    "SS-810-8": "SS-810-1-8",
    "SS-43S4": "SS-43GS4",
    "THT-3R60-12.70-1.24": 'TUBING 1/2" x 0.049" (1.24mm)',
    "THT-3R60-12.70-0.89": 'TUBING 1/2" x 0.035" (0.89mm)',
    "THT-3R60-6.35-0.89": 'TUBING 1/4" x 0.035" (0.89mm)',
}

_TAG_RE = re.compile(
    r"\b(?:PI|PT|PIT|PDI|PDIT|LT|LI|LIT|FT|FIT|FE|FV|PV|PIC|PCV|PSV|XV|AV|AI|AT|AIT|QY|TT|TI|TE|TC|TL|HC|LS|PS|FS|SV|SOV)[-_ ]?\d{3,5}[A-Z]?\b",
    re.I,
)


def _norm_code(code: str) -> str:
    c = (code or "").upper().strip()
    c = re.sub(r"-(O2|SC11)$", "", c)
    return _CODE_EQ.get(c, c)


def _parse_num(s: str) -> float:
    m = re.search(r"(\d+(?:[.,]\d+)?)", s or "")
    return float(m.group(1).replace(",", ".")) if m else 0.0


def _ceil6(m: float) -> int:
    return int(math.ceil(m / 6.0) * 6) if m > 0 else 0


def _rect_to_norm(pg: pymupdf.Page, rect: pymupdf.Rect) -> Optional[List[float]]:
    r = pymupdf.Rect(rect)
    if pg.rotation != 0:
        r = r * pg.rotation_matrix
    pw = pg.rect.width or 1.0
    ph = pg.rect.height or 1.0
    nx0 = max(0.0, min(1.0, (r.x0 - pg.rect.x0) / pw))
    ny0 = max(0.0, min(1.0, (r.y0 - pg.rect.y0) / ph))
    nx1 = max(0.0, min(1.0, (r.x1 - pg.rect.x0) / pw))
    ny1 = max(0.0, min(1.0, (r.y1 - pg.rect.y0) / ph))
    if nx1 <= nx0 or ny1 <= ny0:
        return None
    return [round(nx0, 5), round(ny0, 5), round(nx1, 5), round(ny1, 5)]


def _classify_inst_area(inst: Dict[str, str]) -> str:
    txt = f"{inst.get('tag','')} {inst.get('loc','')} {inst.get('pid','')} {inst.get('obs','')}".upper()
    if any(k in txt for k in ("WLR655", "TO-6500", "6550", "6551", "6552", "P06")):
        return "Cooling System"
    if any(k in txt for k in ("NG1750", "K03")):
        return "Nitrogen Storage + Backup"
    if any(
        k in txt
        for k in (
            "TC-1610", "TC-1620", "TC-1640", "DRIOX", "XL16", "XG16", "XGV16",
            "J01", "J02", "J04", "J06", "M02", "1611", "1621", "1640", "1641", "1680", "1690",
        )
    ):
        return "Oxygen Storage + Backup"
    return "Core Plant"


def _canonical_bom_key(doc_code: str, page: int, desc: str, dim: str, code_raw: str) -> str:
    c = (code_raw or "").strip()
    d_up = (desc or "").upper()
    if c.upper() == "P/LINDE":
        return "P/LINDE"
    if "TUBING" in d_up:
        if "1/4" in dim or "T4" in c.upper():
            return 'TUBING 1/4" x 0.035" (0.89mm)'
        if "0,049" in dim or "0.049" in dim:
            return 'TUBING 1/2" x 0.049" (1.24mm)' + (" [PNEUM]" if "8001" in doc_code else "")
        return 'TUBING 1/2" x 0.035" (0.89mm)'
    if c and c != "-" and "OBSERVA" not in c.upper():
        nc = _norm_code(c)
        if "8001" in doc_code and nc in ("SS-810-1-8", "SS-810-1-4"):
            return f"{nc} [PNEUM]"
        return nc
    if "CHICOTE" in d_up:
        return "CHICOTE-FLEX-1/4-O2"
    if "UNIÃO MACHO/FÊMEA" in d_up and "1/2" in dim:
        return "SS-8-A"
    if "TÊ NORMAL" in d_up and "1/2" in dim:
        return "SS-8-T"
    if page == 12:
        if "MANGUEIRA" in d_up:
            return "MANG-SAE100R3-1.5-3M"
        if "CONECTOR FEMEA" in d_up or "GIRATORIO" in d_up:
            return "CON-FEM-JIC37-1.5-INOX"
        if "ADAPTADOR MACHO" in d_up:
            return "ADAPT-JIC37-NPT-1.5-INOX"
        if "BUCHA" in d_up and "1/2" in dim and "1 1/2" in dim:
            return "BUCHA-RED-2BSPx1.5NPT-INOX"
        if "BUCHA" in d_up:
            return "BUCHA-RED-2BSPx0.5NPT-INOX"
        if "TE EM" in d_up:
            return "TE-2BSP-INOX"
        if "TUBO EM" in d_up:
            return "TUBO-INOX304-2-SCH40"
        if "UNIÃO MACHO/FEMA" in d_up or "UNIÃO MACHO/FÊMEA" in d_up:
            return "UNIAO-MF-2BSP-INOX"
    return f"P{page}:{desc[:28]}"


def _parse_zh_pdf(abs_pdf: str, rel_path: str, doc_code: str) -> List[Dict[str, Any]]:
    doc = pymupdf.open(long_path(abs_pdf))
    pages_out: List[Dict[str, Any]] = []
    try:
        for pno in range(1, len(doc)):
            pg = doc[pno]
            annots = []
            for a in (pg.annots() or []):
                c = re.sub(r"\s+", " ", (a.info or {}).get("content", "")).strip()
                if c:
                    annots.append((a.rect.y0, a.rect.x0, a.rect.y1, a.rect.x1, c, a.rect))
            right = [x for x in annots if x[1] >= 700]
            if not right:
                continue
            y_mat = min([x[0] for x in right if x[4].upper() == "ITEM"], default=60.0)
            y_inst = min([x[0] for x in right if "INSTRUMENTO" in x[4].upper() and x[1] >= 740], default=400.0)
            y_notas = min([x[0] for x in right if x[4].upper().startswith("NOTAS")], default=650.0)
            y_tb = 740.0

            # Extract exact CAD table vector gridlines for pixel-aligned BOM row boxes
            bom_hlines: List[float] = []
            tbl_x0, tbl_x1 = 739.2, 1162.1
            for d in pg.get_drawings():
                dr = d["rect"]
                if 734.0 <= dr.x0 <= 746.0 and 1155.0 <= dr.x1 <= 1170.0 and dr.y0 < y_inst:
                    tbl_x0, tbl_x1 = dr.x0, dr.x1
                    bom_hlines.append(round(dr.y0, 2))
                    bom_hlines.append(round(dr.y1, 2))
            bom_hlines = sorted(set(bom_hlines))
            # Filter out lines closer than 4pt
            dedup_h: List[float] = []
            for yv in bom_hlines:
                if not dedup_h or (yv - dedup_h[-1]) >= 4.0:
                    dedup_h.append(yv)
            bom_hlines = dedup_h

            bom_annots = [x for x in right if (y_mat + 14) <= x[0] < (y_inst - 4)]
            item_anchors = sorted(
                [(x[0], int(x[4])) for x in bom_annots if x[1] < 768 and x[4].isdigit()],
                key=lambda t: t[0],
            )
            bom_rows: List[Dict[str, Any]] = []
            for idx, (ya, ino) in enumerate(item_anchors):
                y_lo = ya - 5
                y_hi = (item_anchors[idx + 1][0] - 5) if idx + 1 < len(item_anchors) else (y_inst - 4)
                band = sorted(
                    [x for x in bom_annots if y_lo <= x[0] < y_hi],
                    key=lambda t: (round(t[0] / 4), t[1]),
                )
                dim = " ".join(x[4] for x in band if 768 <= x[1] < 824).strip()
                desc = " ".join(x[4] for x in band if 824 <= x[1] < 945).strip()
                cod = " ".join(x[4] for x in band if 1005 <= x[1] < 1090).strip()
                parc = " ".join(x[4] for x in band if 1090 <= x[1] < 1126).strip()
                ger = " ".join(x[4] for x in band if x[1] >= 1126).strip()
                if not desc and not cod:
                    continue
                # Snap row y0..y1 to exact CAD table gridlines bracketing the item number center
                item_yc = ya + 6.0
                above = [hl for hl in bom_hlines if hl <= item_yc]
                below = [hl for hl in bom_hlines if hl > item_yc]
                if above and below and (below[0] - above[-1]) <= 45.0:
                    ry0, ry1 = above[-1] + 0.6, below[0] - 0.6
                elif below:
                    ry1 = below[0] - 0.6
                    ry0 = ry1 - 21.5
                else:
                    ry0, ry1 = min(x[0] for x in band) - 1.0, max(x[2] for x in band) + 1.0
                row_rect = pymupdf.Rect(tbl_x0 + 0.5, ry0, tbl_x1 - 0.5, ry1)
                nb = _rect_to_norm(pg, row_rect)
                bbox_str = f"{row_rect.x0:.1f},{row_rect.y0:.1f},{row_rect.x1:.1f},{row_rect.y1:.1f}"
                key = _canonical_bom_key(doc_code, pno + 1, desc, dim, cod)
                bom_rows.append({
                    "item": ino,
                    "key": key,
                    "dim": dim,
                    "desc": desc,
                    "codeRaw": cod,
                    "parcial": parc,
                    "geral": ger,
                    "qty": _parse_num(ger),
                    "unit": "m" if ("m" in ger.lower() and "pç" not in ger.lower()) else "pç",
                    "normBbox": nb,
                    "bbox": bbox_str,
                })

            hdr = [x for x in right if abs(x[0] - y_inst) <= 8]
            x_valv = next((x[1] for x in hdr if "VALV" in x[4].upper()), 834.0)
            x_loc = next((x[1] for x in hdr if "LOCA" in x[4].upper()), 930.0)
            x_pid = next((x[1] for x in hdr if "P&ID" in x[4].upper()), 1040.0)
            x_obs = next((x[1] for x in hdr if "OBS" in x[4].upper()), 1085.0)

            inst_annots = sorted(
                [x for x in right if (y_inst + 10) <= x[0] < (y_notas - 4) and x[1] >= 750],
                key=lambda t: (t[0], t[1]),
            )
            irows_raw: List[List[Any]] = []
            for x in inst_annots:
                if irows_raw and abs(x[0] - irows_raw[-1][0]) <= 7:
                    irows_raw[-1][1].append(x)
                else:
                    irows_raw.append([x[0], [x]])

            instruments: List[Dict[str, Any]] = []
            for _, grp in irows_raw:
                grp.sort(key=lambda t: t[1])
                tag_items = [x for x in grp if x[1] < x_valv - 5]
                tag = " ".join(x[4] for x in tag_items).strip()
                loc = " ".join(x[4] for x in grp if (x_loc - 10) <= x[1] < (x_pid - 10)).strip()
                pid = (
                    " ".join(x[4] for x in grp if (x_pid - 10) <= x[1] < (x_obs - 10)).strip()
                    if any("P&ID" in h[4].upper() for h in hdr)
                    else ""
                )
                obs = " ".join(x[4] for x in grp if x[1] >= (x_obs - 15)).strip()
                t_rect = None
                if tag_items:
                    t_rect = pymupdf.Rect(
                        min(x[1] for x in tag_items),
                        min(x[0] for x in tag_items),
                        max(x[3] for x in tag_items),
                        max(x[2] for x in tag_items),
                    )
                if tag or loc:
                    instruments.append({
                        "tag": tag,
                        "loc": loc,
                        "pid": pid,
                        "obs": obs,
                        "normBbox": _rect_to_norm(pg, t_rect) if t_rect else None,
                        "bbox": f"{t_rect.x0:.1f},{t_rect.y0:.1f},{t_rect.x1:.1f},{t_rect.y1:.1f}" if t_rect else "",
                    })

            notes = [
                x[4]
                for x in sorted([x for x in right if (y_notas + 8) <= x[0] < y_tb], key=lambda t: (t[0], t[1]))
            ]
            o2_req = any(re.search(r"LS 034|OXIG|P/\s*O2", n, re.I) for n in notes)
            pages_out.append({
                "docCode": doc_code,
                "relPath": rel_path,
                "page": pno + 1,
                "o2Req": o2_req,
                "bom": bom_rows,
                "instruments": instruments,
                "notes": notes,
            })
    finally:
        doc.close()
    return pages_out


def _parse_solo_quote_pdf(abs_pdf: str, rel_path: str) -> List[Dict[str, Any]]:
    doc = pymupdf.open(long_path(abs_pdf))
    items: List[Dict[str, Any]] = []
    try:
        for pno, pg in enumerate(doc):
            drawings = pg.get_drawings()
            hlines = sorted(
                set(
                    round(d["rect"].y0, 1)
                    for d in drawings
                    if abs(d["rect"].y1 - d["rect"].y0) < 2 and (d["rect"].x1 - d["rect"].x0) > 300
                )
            )
            words = pg.get_text("words")
            for y0, y1 in zip(hlines[:-1], hlines[1:]):
                if y1 - y0 < 8:
                    continue
                rw = [w for w in words if (y0 - 1) <= (w[1] + w[3]) / 2.0 <= (y1 + 1)]
                it = "".join(w[4] for w in sorted(rw, key=lambda w: (w[1], w[0])) if w[0] < 80).strip()
                if not it.isdigit():
                    continue
                code = "".join(w[4] for w in sorted(rw, key=lambda w: (w[1], w[0])) if 165 <= w[0] < 238).strip()
                desc = " ".join(w[4] for w in sorted(rw, key=lambda w: (w[1], w[0])) if 238 <= w[0] < 445).strip()
                qty_s = " ".join(w[4] for w in sorted(rw, key=lambda w: (w[1], w[0])) if 445 <= w[0] < 520).strip()
                row_rect = pymupdf.Rect(46.0, y0, 545.0, y1)
                nb = _rect_to_norm(pg, row_rect)
                items.append({
                    "itemNo": int(it),
                    "page": pno + 1,
                    "relPath": rel_path,
                    "codeRaw": code,
                    "key": _norm_code(code),
                    "qty": _parse_num(qty_s),
                    "desc": desc,
                    "normBbox": nb,
                    "bbox": f"{row_rect.x0:.1f},{row_rect.y0:.1f},{row_rect.x1:.1f},{row_rect.y1:.1f}",
                })
    finally:
        doc.close()
    items.sort(key=lambda x: x["itemNo"])
    return items


# Master catalog metadata (descriptions, Lote, LP 1003 mapping, purchase recommendation, RFI notes)
_MASTER_SPEC: List[Dict[str, Any]] = [
    {"item": 1, "key": 'TUBING 1/4" x 0.035" (0.89mm)', "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.1", "code": "THT-3R60-6.35-0.89-O2 (ROLO)", "unit": "m", "o2": True, "qtdCompra": 450, "forceStatus": "FORA_SPEC",
     "desc": 'Tubing Aço Inox 316/316L sem costura, ASTM A269, 1/4" OD x 0,035" (0,89mm) em ROLOS sem emendas. Limpo p/ O2 (ASTM G93 / LS 034-60X).',
     "note": "Solo cotou 420m em BARRAS de 6m (+5m) + 48 uniões SS-400-6. Viola SD 1001 §8.1 (exige rolos sem emendas). Compra rec.: 450m em rolos."},
    {"item": 2, "key": 'TUBING 1/2" x 0.035" (0.89mm)', "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2", "code": "THT-3R60-12.70-0.89-O2", "unit": "m", "o2": True, "qtdCompra": 222,
     "desc": 'Tubing Aço Inox 316/316L sem costura, ASTM A269, 1/2" OD x 0,035" (0,89mm), barra 6m. Limpo p/ O2 (ASTM G93 / LS 034-60X).',
     "note": "37 barras de 6m = 222m exatos (Solo arredondou por página p/ 228m = +6m)."},
    {"item": 3, "key": 'TUBING 1/2" x 0.049" (1.24mm)', "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2", "code": "THT-3R60-12.70-1.24-O2", "unit": "m", "o2": True, "qtdCompra": 72,
     "desc": 'Tubing Aço Inox 316/316L sem costura, ASTM A269, 1/2" OD x 0,049" (1,24mm), barra 6m. Limpo p/ O2 (ASTM G93 / LS 034-60X).',
     "note": "71m líquidos -> 12 barras de 6m = 72m (Solo arredondou por página p/ 78m = +7m)."},
    {"item": 4, "key": "SS-810-1-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-1-8-O2", "unit": "pç", "o2": True, "qtdCompra": 157,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/2" NPT Macho. Limpo p/ O2.',
     "note": "Bate exato com ZH 8002 (grafado SS-810-8 nos desenhos)."},
    {"item": 5, "key": "SS-810-1-4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-1-4-O2", "unit": "pç", "o2": True, "qtdCompra": 22, "forceStatus": "ERRO_ZH",
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/4" NPT Macho. Limpo p/ O2.',
     "note": "RFI-04 (ERRO ZH 8002 P7): 5 PDIs x 2 pçs = 10 pçs, mas desenho imprimiu 4 (Solo copiou 4). Compra rec.: 22 pçs (ou 16 se Linde confirmar 4)."},
    {"item": 6, "key": "SS-810-3", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-3-O2", "unit": "pç", "o2": True, "qtdCompra": 37,
     "desc": 'Tê União Aço Inox 316, dupla anilha 1/2" OD. Limpo p/ O2.', "note": "Bate exato com ZH 8002."},
    {"item": 7, "key": "SS-810-7-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-7-8-O2", "unit": "pç", "o2": True, "qtdCompra": 3,
     "desc": 'Conector Fêmea Aço Inox 316, dupla anilha 1/2" OD x 1/2" NPT Fêmea. Limpo p/ O2.', "note": "Bate exato com ZH 8002."},
    {"item": 8, "key": "SS-8-HLN-4.00", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-8-HLN-4.00-O2", "unit": "pç", "o2": True, "qtdCompra": 7,
     "desc": 'Niple Sextavado Longo Aço Inox 316, comp. 4", 1/2" NPT Macho. Limpo p/ O2.', "note": "Bate exato com ZH 8002 P2."},
    {"item": 9, "key": "SS-8-A", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-8-A-O2", "unit": "pç", "o2": True, "qtdCompra": 7,
     "desc": 'Adaptador / União Macho-Fêmea Aço Inox 316, 1/2" NPT Fêmea x 1/2" NPT Macho. Limpo p/ O2.', "note": "Bate exato com ZH 8002 P2."},
    {"item": 10, "key": "SS-8-T", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-8-T-O2", "unit": "pç", "o2": True, "qtdCompra": 1,
     "desc": 'Tê Fêmea Normal Aço Inox 316, 1/2" NPT Fêmea. Limpo p/ O2.', "note": "Bate exato com ZH 8002 P16."},
    {"item": 11, "key": "SS-400-1-4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-1-4-O2", "unit": "pç", "o2": True, "qtdCompra": 18,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/4" OD x 1/4" NPT Macho. Limpo p/ O2.',
     "note": "CORRIGIDO: Solo cotou 36 (#46=18 + #52=18) vs 18 em ZH 8002 P15(12)+P16(6) -> +18 pçs A MAIS (+100%)."},
    {"item": 12, "key": "SS-400-1-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-1-8-O2", "unit": "pç", "o2": True, "qtdCompra": 9,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/4" OD x 1/2" NPT Macho. Limpo p/ O2.', "note": "Bate exato com ZH 8002."},
    {"item": 13, "key": "SS-400-11-4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-11-4-O2", "unit": "pç", "o2": True, "qtdCompra": 8,
     "desc": 'Conector Macho para Painel (Bulkhead) Aço Inox 316, 1/4" OD x 1/4" NPT Macho. Limpo p/ O2.',
     "note": "CORRIGIDO: Solo cotou 14 (#44=6 + #50=8) vs 8 em ZH 8002 P15(6)+P16(2) -> +6 pçs A MAIS (+75%)."},
    {"item": 14, "key": "SS-400-3", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-3-O2", "unit": "pç", "o2": True, "qtdCompra": 9,
     "desc": 'Tê União Aço Inox 316, dupla anilha 1/4" OD. Limpo p/ O2.', "note": "Bate exato com ZH 8002 P15."},
    {"item": 15, "key": "SS-400-7-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-7-8-O2", "unit": "pç", "o2": True, "qtdCompra": 1,
     "desc": 'Conector Fêmea Aço Inox 316, dupla anilha 1/4" OD x 1/2" NPT Fêmea. Limpo p/ O2.', "note": "Bate exato com ZH 8002 P16."},
    {"item": 16, "key": "SS-400-6", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-6-O2", "unit": "pç", "o2": True, "qtdCompra": 10, "forceStatus": "FORA_SPEC",
     "desc": 'União Igual Aço Inox 316, dupla anilha 1/4" OD (OPCIONAL c/ rolo sem emendas). Limpo p/ O2.',
     "note": "RFI-01: Com tubing 1/4\" em ROLO (SD 1001 §8.1), eliminar emendas a cada 6m; manter ~10 pçs reserva (vs 48 na Solo)."},
    {"item": 17, "key": "SS-45S8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.X", "code": "SS-45S8-SC11", "unit": "un", "o2": True, "qtdCompra": 63,
     "desc": 'Válvula Esfera Monobloco 2 Vias Série 40, Aço Inox 316, 2500 psig, dupla anilha 1/2" OD. Limpa p/ O2 (SC-11).',
     "note": "Bate exato com ZH 8002 (63 un). Sem linha própria na LP 1003."},
    {"item": 18, "key": "SS-43GS4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.5", "code": "SS-43GS4-SC11", "unit": "un", "o2": True, "qtdCompra": 12,
     "desc": 'Válvula Esfera Monobloco 2 Vias Série 40G, Aço Inox 316, dupla anilha 1/4" OD. Limpa p/ O2 (SC-11).',
     "note": "Bate exato com ZH 8002 P15 (12 un) e item 1.10.3.5 da LP 1003."},
    {"item": 19, "key": "CHICOTE-FLEX-1/4-O2", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.4", "code": "CHICOTE-FLEX-1/4-O2", "unit": "un", "o2": True, "qtdCompra": 8,
     "desc": 'Chicote Flexível em Aço Inox 316, 1/4" NPT Fêmea x 1/4" NPT Macho. Limpo p/ O2.',
     "note": "FALTANDO na Solo! Corresponde ao item 1.10.3.4 da LP 1003 (P15=6 + P16=2)."},
    {"item": 20, "key": "KFFS-N4T4-1", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.X", "code": "KFFS-N4T4-1 (O2)", "unit": "pç", "o2": True, "qtdCompra": 30,
     "desc": 'Flange Oval em Aço Inox 316, DIN 61518 x 1/2" NPT Fêmea (c/ parafusos e junta PTFE). Limpo p/ O2.',
     "note": "FALTANDO na Solo (30 pçs em P4/P5/P6/P9/P10/P11). RFI-02: confirmar MEI vs Linde."},
    {"item": 21, "key": 'TUBING 1/2" x 0.049" (1.24mm) [PNEUM]', "lote": "B - Pneumático (Ar Inst.)", "lp": "1.10.3.2", "code": "SS-T8-S-049-6ME (STD)", "unit": "m", "o2": False, "qtdCompra": 90,
     "desc": 'Tubing Aço Inox 316/316L sem costura, 1/2" OD x 0,049" (1,24mm), barra 6m. Ar de instrumento (SEM limpeza O2).',
     "note": "FALTANDO 100% na Solo! Todo o caderno ZH 8001 P2-P5 foi omitido (90m = 15 barras)."},
    {"item": 22, "key": "SS-810-1-8 [PNEUM]", "lote": "B - Pneumático (Ar Inst.)", "lp": "1.10.3.2b", "code": "SS-810-1-8 (STD)", "unit": "pç", "o2": False, "qtdCompra": 33,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/2" NPT Macho. Ar de instrumento (SEM limpeza O2).',
     "note": "FALTANDO 100% na Solo (ZH 8001 P2-P5)."},
    {"item": 23, "key": "SS-810-1-4 [PNEUM]", "lote": "B - Pneumático (Ar Inst.)", "lp": "1.10.3.2b", "code": "SS-810-1-4 (STD)", "unit": "pç", "o2": False, "qtdCompra": 33,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/4" NPT Macho. Ar de instrumento (SEM limpeza O2).',
     "note": "FALTANDO 100% na Solo (ZH 8001 P2-P5)."},
    {"item": 24, "key": "MANG-SAE100R3-1.5-3M", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "MANG-SAE100R3-1.5-3M", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Mangueira Hidráulica SAE 100 R3, DN 1.1/2", comp. 3000 mm (terminais prensados JIC 37°).',
     "note": "FALTANDO na Solo — ZH 8002 P12 inteira pulada (RFI-03: Instrumentação vs Tubulação)."},
    {"item": 25, "key": "CON-FEM-JIC37-1.5-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "CON-FEM-JIC37-1.5-INOX", "unit": "pç", "o2": False, "qtdCompra": 18,
     "desc": 'Conector Fêmea Giratório Prensado 1.1/2" JIC 37° em Aço Inox 316.', "note": "FALTANDO na Solo (ZH 8002 P12)."},
    {"item": 26, "key": "ADAPT-JIC37-NPT-1.5-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "ADAPT-JIC37-NPT-1.5-INOX", "unit": "pç", "o2": False, "qtdCompra": 18,
     "desc": 'Adaptador Macho 1.1/2" JIC 37° x 1.1/2" NPT Macho em Aço Inox 316.', "note": "FALTANDO na Solo (ZH 8002 P12)."},
    {"item": 27, "key": "BUCHA-RED-2BSPx1.5NPT-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "BUCHA-RED-2BSPx1.5NPT-INOX", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Bucha de Redução 2" BSP x 1.1/2" NPT em Aço Inox 316.', "note": "FALTANDO na Solo (ZH 8002 P12)."},
    {"item": 28, "key": "TE-2BSP-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "TE-2BSP-INOX", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Tê 2" BSP em Aço Inox 316.', "note": "FALTANDO na Solo (ZH 8002 P12)."},
    {"item": 29, "key": "TUBO-INOX304-2-SCH40", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "TUBO-INOX304-2-SCH40", "unit": "m", "o2": False, "qtdCompra": 12,
     "desc": 'Tubo em Aço Inox 304 SCH 40, DN 2" (barra 6m).', "note": "FALTANDO na Solo (9m líquidos -> 12m = 2 barras)."},
    {"item": 30, "key": "BUCHA-RED-2BSPx0.5NPT-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "BUCHA-RED-2BSPx0.5NPT-INOX", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Bucha de Redução 2" BSP x 1/2" NPT em Aço Inox 316.', "note": "FALTANDO na Solo (ZH 8002 P12)."},
    {"item": 31, "key": "UNIAO-MF-2BSP-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "UNIAO-MF-2BSP-INOX", "unit": "pç", "o2": False, "qtdCompra": 3,
     "desc": 'União Macho/Fêmea 2" BSP em Aço Inox 316.', "note": "FALTANDO na Solo (ZH 8002 P12)."},
    {"item": 32, "key": "CANALETA-38x38-GF-#14", "lote": "D - Proteção Mecânica", "lp": "1.10.1 / 1.10.3", "code": "CANALETA-38x38-GF-#14", "unit": "m", "o2": False, "qtdZhDefault": 400, "qtdCompra": 420,
     "desc": "Canaleta 38x38mm c/ tampa, Aço Carbono Galv. a Fogo #14/#18, p/ proteção de tubings (SD 1001 §8.3).",
     "note": "FALTANDO na Solo e ausente na planilha de eletrocalhas! Estimativa ~50% dos 798m de tubing agrupados."},
    {"item": 33, "key": "ACESS-CANALETA-38x38-GF", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "ACESS-CANALETA-38x38-GF", "unit": "pç", "o2": False, "qtdZhDefault": 45, "qtdCompra": 45,
     "desc": "Acessórios p/ Canaleta 38x38mm Galv. a Fogo (curvas 90/45 horiz./vert. e tês c/ tampa, SD 1001 §8.3).", "note": "Complemento obrigatório SD 1001 §8.3."},
    {"item": 34, "key": "TALA-PARAF-LENTILHA-38x38", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "TALA-PARAF-LENTILHA-38x38", "unit": "cj", "o2": False, "qtdZhDefault": 150, "qtdCompra": 160,
     "desc": "Conjunto Tala de Junção + Parafusos Cabeça Lentilha p/ Canaleta 38x38mm (SD 1001 §8.3).", "note": "Exigido explicitamente em SD 1001 §8.3."},
    {"item": 35, "key": "SUP-CANALETA-38x38-GF", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "SUP-CANALETA-38x38-GF", "unit": "cj", "o2": False, "qtdZhDefault": 140, "qtdCompra": 140,
     "desc": "Suporte / Mão-Francesa Galv. a Fogo c/ chumbadores e vergalhões p/ Canaleta 38x38mm.", "note": "SD 1001 §8.3 + WM-PA-470."},
    {"item": 36, "key": "PLACA-ID-TUBING-ANALISE", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "PLACA-ID-TUBING-ANALISE", "unit": "un", "o2": False, "qtdZhDefault": 150, "qtdCompra": 160,
     "desc": 'Placa/Etiqueta "TUBINGS DE ANÁLISE" a cada 3m e entradas de salas/painéis (SD 1001 p.6).', "note": "Obrigatório SD 1001 p.6."},
    {"item": 37, "key": "ABRAC-TUBING-1/4-1/2", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "ABRAC-TUBING-1/4-1/2", "unit": "un", "o2": False, "qtdZhDefault": 300, "qtdCompra": 320,
     "desc": 'Abraçadeira / Grampo de fixação p/ Tubing 1/4" e 1/2" OD (inclinação mínima 1:12, ZH 8002 P3 Nota 3).', "note": "Fixação mecânica de tubings."},
    {"item": 38, "key": "PEDESTAL-INST-2-GF", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "PEDESTAL-INST-2-GF", "unit": "cj", "o2": False, "qtdZhDefault": 50, "qtdCompra": 50,
     "desc": 'Pedestal / Suporte de Instrumento em Tubo 2" SCH40 Galv. a Fogo (h=1,5m, chapa base e U-bolt 2", WM-PA-469).', "note": "SD 1001 p.3-4 (~50 transmissores de campo)."},
    {"item": 39, "key": "FITA-PTFE-O2-12MM", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "FITA-PTFE-O2-12MM", "unit": "rl", "o2": True, "qtdZhDefault": 35, "qtdCompra": 40,
     "desc": "Fita Veda-Rosca PTFE Alta Densidade certificada p/ Oxigênio (isenta de óleo/graxa, ASTM G93, 12mmx10m).", "note": "Obrigatória p/ ~250+ roscas NPT do Lote A."},
    {"item": 40, "key": "SS-810-SET-O2", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "SS-810-SET-O2 (FERRULES 1/2)", "unit": "cj", "o2": True, "qtdZhDefault": 25, "qtdCompra": 25,
     "desc": 'Jogo de Anilhas Sobressalentes (ferrules) Aço Inox 316 p/ 1/2" OD. Limpo p/ O2.', "note": "Reserva técnica ~10%."},
    {"item": 41, "key": "SS-400-SET-O2", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "SS-400-SET-O2 (FERRULES 1/4)", "unit": "cj", "o2": True, "qtdZhDefault": 15, "qtdCompra": 15,
     "desc": 'Jogo de Anilhas Sobressalentes (ferrules) Aço Inox 316 p/ 1/4" OD. Limpo p/ O2.', "note": "Reserva técnica ~10%."},
    {"item": 42, "key": "SNOOP-O2-DETECTOR", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "SNOOP-O2-DETECTOR", "unit": "fr", "o2": True, "qtdZhDefault": 6, "qtdCompra": 6,
     "desc": "Solução Detectora de Vazamento compatível com Oxigênio (isenta de óleo, 236 ml, tipo Snoop).", "note": "Comissionamento / teste de estanqueidade O2."},
    {"item": 43, "key": "TAG-INOX-TUBING", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "TAG-INOX-TUBING", "unit": "un", "o2": False, "qtdZhDefault": 160, "qtdCompra": 160,
     "desc": "Plaqueta de Identificação de TAG em Aço Inox 316 gravada c/ arame/abraçadeira inox p/ tubings.", "note": "Identificação nas extremidades (campo + painel)."},
    {"item": 44, "key": "P/LINDE", "lote": "E - Somente Montagem (Linde)", "lp": "1.10.3 (MO)", "code": "P/LINDE (MANIFOLD 3-VIAS)", "unit": "un", "o2": False, "qtdZhDefault": 13, "qtdCompra": 0, "forceStatus": "LINDE",
     "desc": "Válvula Manifold 3 Vias em Aço Inox 316, DIN 61518 — FORNECIMENTO LINDE (somente montagem).",
     "note": "Não comprar (marcado P/LINDE em ZH 8002 P4-P8). Prever apenas HH de montagem."},
]


def build_hookup_audit(
    conn: sqlite3.Connection,
    proj_dir: str,
) -> Optional[Dict[str, Any]]:
    """Auto-discover ZH 8001/8002 + Solo quote PDF and build the structured hookup audit."""
    zh_rows = conn.execute(
        """
        SELECT rel_path, doc_code FROM files
        WHERE is_latest = 1 AND lower(ext) = '.pdf'
          AND (upper(rel_path) LIKE '%ZH 8001%' OR upper(rel_path) LIKE '%ZH 8002%')
        ORDER BY rel_path
        """
    ).fetchall()
    if not zh_rows:
        return None

    # Deduplicate by doc_code (prefer EMISSAO-B / Recebidos_OneDrive)
    zh_docs: Dict[str, Tuple[str, str]] = {}
    for r in zh_rows:
        rp = r["rel_path"]
        dc = r["doc_code"] or Path(rp).stem
        k = "ZH 8001" if "8001" in rp.upper() else "ZH 8002"
        if k not in zh_docs or "RECEBIDOS_ONEDRIVE" in rp.upper():
            zh_docs[k] = (rp, dc)

    # Locate Solo / Swagelok quote PDF (verify it actually contains Swagelok/tubing codes, not a transformer quote!)
    solo_rel: Optional[str] = None
    solo_abs: Optional[str] = None
    cand_pdfs: List[Tuple[str, str]] = []
    for qr in conn.execute(
        """
        SELECT rel_path FROM files
        WHERE lower(ext) = '.pdf' AND upper(rel_path) LIKE '%SOLO%'
        ORDER BY is_latest DESC, rel_path
        """
    ).fetchall():
        cp = strip_long_path(os.path.abspath(os.path.join(proj_dir, qr["rel_path"])))
        if os.path.exists(long_path(cp)):
            cand_pdfs.append((qr["rel_path"], cp))
    cot_dir = os.path.join(proj_dir, "02 - Cotacoes e Materiais", "Cotacoes")
    if os.path.isdir(long_path(cot_dir)):
        for fn in sorted(os.listdir(long_path(cot_dir))):
            if fn.lower().endswith(".pdf") and "solo" in fn.lower():
                cp = strip_long_path(os.path.abspath(os.path.join(cot_dir, fn)))
                rp_c = os.path.relpath(cp, proj_dir)
                if not any(x[1] == cp for x in cand_pdfs):
                    cand_pdfs.insert(0, (rp_c, cp))
    for rp_c, cp in cand_pdfs:
        try:
            d_chk = pymupdf.open(long_path(cp))
            p1_txt = (d_chk[0].get_text("text") or "") if len(d_chk) else ""
            d_chk.close()
            if re.search(r"SWAGELOK|THT-3R60|SS-810|SS-45S8|SS-8-HLN", p1_txt, re.I):
                solo_rel = rp_c
                solo_abs = cp
                break
        except Exception:
            continue

    # Parse ZH 8001 & ZH 8002
    all_zh_pages: List[Dict[str, Any]] = []
    zh_by_key: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    zh_qty_by_key: Dict[str, float] = defaultdict(float)
    zh_areas_by_key: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))

    for k in sorted(zh_docs.keys()):
        rp, dc = zh_docs[k]
        abs_p = strip_long_path(os.path.abspath(os.path.join(proj_dir, rp)))
        if not os.path.exists(long_path(abs_p)):
            continue
        parsed_pgs = _parse_zh_pdf(abs_p, rp, dc)
        for pg_obj in parsed_pgs:
            all_zh_pages.append(pg_obj)
            # Area weights for this typical page
            insts = pg_obj["instruments"]
            if "8002" in k and pg_obj["page"] == 12:
                weights = {"Oxygen Storage + Backup": 1.0}
            elif not insts:
                weights = {"Core Plant": 1.0}
            else:
                cnts: Dict[str, int] = defaultdict(int)
                for ins in insts:
                    cnts[_classify_inst_area(ins)] += 1
                tot_c = sum(cnts.values()) or 1
                weights = {ak: av / tot_c for ak, av in cnts.items()}
            tags_list = [i["tag"] for i in insts if i["tag"] and i["tag"] != "-"]
            for b in pg_obj["bom"]:
                bk = b["key"]
                zh_qty_by_key[bk] += b["qty"]
                for ak, w in weights.items():
                    zh_areas_by_key[bk][ak] += b["qty"] * w
                zh_by_key[bk].append({
                    "docCode": dc,
                    "shortDoc": k,
                    "relPath": rp,
                    "page": pg_obj["page"],
                    "bomItem": b["item"],
                    "qty": b["qty"],
                    "parcial": b["parcial"],
                    "geral": b["geral"],
                    "normBbox": b["normBbox"],
                    "bbox": b["bbox"],
                    "tags": tags_list[:12],
                })

    # Parse Solo PDF
    solo_items: List[Dict[str, Any]] = []
    solo_by_key: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    solo_qty_by_key: Dict[str, float] = defaultdict(float)
    if solo_abs and solo_rel:
        solo_items = _parse_solo_quote_pdf(solo_abs, solo_rel)
        for si in solo_items:
            sk = si["key"]
            solo_qty_by_key[sk] += si["qty"]
            solo_by_key[sk].append(si)

    # Assemble consolidated 44-item audit table
    audit_items: List[Dict[str, Any]] = []
    item_by_key: Dict[str, Dict[str, Any]] = {}
    for spec in _MASTER_SPEC:
        mk = spec["key"]
        q_zh = zh_qty_by_key.get(mk, 0.0)
        if q_zh == 0.0 and "qtdZhDefault" in spec:
            q_zh = float(spec["qtdZhDefault"])
        q_solo = solo_qty_by_key.get(mk, 0.0)
        q_lp = 0.0
        delta = round(q_solo - q_zh, 2)
        if spec.get("forceStatus"):
            status = spec["forceStatus"]
        elif q_solo == 0 and q_zh > 0:
            status = "FALTANDO"
        elif abs(delta) < 0.01:
            status = "OK"
        elif delta > 0:
            status = "A_MAIS"
        else:
            status = "FALTANDO"

        areas_dict = {ak: round(av, 1) for ak, av in sorted(zh_areas_by_key.get(mk, {}).items())}
        rec = {
            "item": spec["item"],
            "key": mk,
            "spotTag": f"HK-{spec['item']:02d} {spec['code']}",
            "lote": spec["lote"],
            "lpItem": spec["lp"],
            "code": spec["code"],
            "desc": spec["desc"],
            "unit": spec["unit"],
            "o2Clean": bool(spec["o2"]),
            "qtdSolo": round(q_solo, 2),
            "qtdLp1003": q_lp,
            "qtdZh": round(q_zh, 2),
            "delta": delta,
            "qtdCompra": spec["qtdCompra"],
            "status": status,
            "note": spec["note"],
            "areas": areas_dict,
            "zhRefs": zh_by_key.get(mk, []),
            "soloRefs": [
                {
                    "itemNo": s["itemNo"],
                    "page": s["page"],
                    "relPath": s["relPath"],
                    "qty": s["qty"],
                    "codeRaw": s["codeRaw"],
                    "normBbox": s["normBbox"],
                    "bbox": s["bbox"],
                }
                for s in solo_by_key.get(mk, [])
            ],
        }
        audit_items.append(rec)
        item_by_key[mk] = rec

    # Summary KPIs
    counts = defaultdict(int)
    for it in audit_items:
        counts[it["status"]] += 1

    # Build 2D sheet specs (to be rendered into crops/pages/ by _render_evidence_crops)
    p2d_docs: List[Dict[str, Any]] = []
    # Group ZH pages by relPath
    zh_pages_by_rel: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for pg_obj in all_zh_pages:
        zh_pages_by_rel[pg_obj["relPath"]].append(pg_obj)

    for k in sorted(zh_docs.keys()):
        rp, dc = zh_docs[k]
        pgs = zh_pages_by_rel.get(rp, [])
        if not pgs:
            continue
        title = "DETALHES TÍPICOS - PNEUMÁTICO" if "8001" in k else "DETALHES TÍPICOS - PROCESSO"
        sheet_pages = []
        for pg_obj in sorted(pgs, key=lambda x: x["page"]):
            spots: List[Dict[str, Any]] = []
            for b in pg_obj["bom"]:
                if not b.get("normBbox"):
                    continue
                hk = item_by_key.get(b["key"])
                st = hk["status"] if hk else "OK"
                sp_tag = hk["spotTag"] if hk else f"#{b['item']} {b['codeRaw']}"
                spots.append({
                    "tag": sp_tag,
                    "kind": "hookup",
                    "hookupItem": hk["item"] if hk else None,
                    "status": st,
                    "meaning": f"{b['desc']} · ZH={b['geral']}" + (f" · Solo={hk['qtdSolo']:g}" if hk else ""),
                    "normBbox": b["normBbox"],
                    "bbox": b["bbox"],
                })
            for ins in pg_obj["instruments"]:
                if not ins.get("normBbox") or not ins.get("tag") or ins["tag"] == "-":
                    continue
                m_tg = _TAG_RE.search(ins["tag"])
                if not m_tg:
                    continue
                spots.append({
                    "tag": m_tg.group(0).upper(),
                    "kind": "inst",
                    "status": "OK",
                    "meaning": f"Instrumento no típico ({ins.get('loc') or 'campo'})",
                    "normBbox": ins["normBbox"],
                    "bbox": ins["bbox"],
                })
            sheet_pages.append({"page": pg_obj["page"], "hotspots": spots})
        p2d_docs.append({
            "rel_path": rp,
            "doc_code": dc,
            "doc_title": title,
            "p2dGroup": "03 · Típicos & Cotação (Tubing / Hook-up)",
            "targetMaxDim": 2600.0,
            "pagesSpec": sheet_pages,
        })

    if solo_rel and solo_items:
        solo_by_pg: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for s in solo_items:
            if not s.get("normBbox"):
                continue
            hk = item_by_key.get(s["key"])
            st = hk["status"] if hk else "OK"
            sp_tag = hk["spotTag"] if hk else f"SOLO #{s['itemNo']} {s['codeRaw']}"
            solo_by_pg[s["page"]].append({
                "tag": sp_tag,
                "kind": "hookup",
                "hookupItem": hk["item"] if hk else None,
                "soloItemNo": s["itemNo"],
                "status": st,
                "meaning": f"Solo #{s['itemNo']} ({s['codeRaw']}): Qtd={s['qty']:g}" + (f" · ZH={hk['qtdZh']:g} · Δ={hk['delta']:+g}" if hk else ""),
                "normBbox": s["normBbox"],
                "bbox": s["bbox"],
            })
        p2d_docs.append({
            "rel_path": solo_rel,
            "doc_code": "COTAÇÃO SOLO (Swagelok)",
            "doc_title": "10112026_SOLO ENGENHARIA (2).pdf — 55 itens cotados",
            "p2dGroup": "03 · Típicos & Cotação (Tubing / Hook-up)",
            "targetMaxDim": 2200.0,
            "pagesSpec": [{"page": p, "hotspots": solo_by_pg[p]} for p in sorted(solo_by_pg.keys())],
        })

    return {
        "summary": {
            "totalItems": len(audit_items),
            "okCount": counts["OK"],
            "missingCount": counts["FALTANDO"],
            "overOrSpecCount": counts["A_MAIS"] + counts["FORA_SPEC"] + counts["ERRO_ZH"],
            "lindeCount": counts["LINDE"],
            "soloQuoteRelPath": solo_rel or "",
            "zhDocs": [{"shortDoc": k, "docCode": v[1], "relPath": v[0]} for k, v in sorted(zh_docs.items())],
        },
        "items": audit_items,
        "p2dDocs": p2d_docs,
    }
