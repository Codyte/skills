"""Instrumentation hook-up / tubing & mechanical quantity auditor + 2D hotspot builder.

Auto-discovers:
  - Pneumatic & Process Hook-Up Typicals (e.g., REF-8001, REF-8002)
  - Third-party tubing/conexões quote PDFs (e.g., vendor_quote.pdf)
  - Project pricing/schedule Excel (e.g., pricing_sheet.xlsx)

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
    r"\b(?:PI|PT|PIT|PDI|PDIT|LT|LI|LIT|FT|FIT|FE|FV|PV|PIC|PCV|PSV|XV|AV|AI|AT|AIT|QY|TT|TI|TE|TC|TL|HC|HS|HV|LS|PS|FS|SV|SOV|AE|JB|JBE|VT|ZS|ZT|XS)[-_ ]?\d{3,5}[A-Z]?\b",
    re.I,
)


def _norm_tag_key(tag: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (tag or "").upper())


def _expand_tag_keys(raw: str) -> List[str]:
    """Expand multi-tag strings like 'PT/FT-800' or '2 QY-2800' into normalized lookup keys."""
    s = (raw or "").upper().strip()
    if not s or s == "-":
        return []
    out: List[str] = []
    # Pattern like PT/FT-800 or PT/PI355B
    m_sl = re.search(r"\b([A-Z]{1,4})/([A-Z]{1,4})[-_ ]?(\d{3,5}[A-Z]?)\b", s)
    if m_sl:
        out.append(_norm_tag_key(f"{m_sl.group(1)}-{m_sl.group(3)}"))
        out.append(_norm_tag_key(f"{m_sl.group(2)}-{m_sl.group(3)}"))
    for m in _TAG_RE.finditer(s):
        k = _norm_tag_key(m.group(0))
        if k and k not in out:
            out.append(k)
    if not out:
        k = _norm_tag_key(s)
        if k:
            out.append(k)
    return out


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
    if re.match(r"^(?:P/(?:CLIENT|OWNER|[A-Z]{2,})|BY[_\s]+(?:CLIENT|OWNER))$", c.upper()):
        return "BY_CLIENT"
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


def _infer_area_from_locacao(loc: str, tag: str = "") -> Tuple[str, str]:
    """Infer plant area code + label from typical LOCAÇÃO/TAG (matches Planta Chave 510..614)."""
    txt = f"{loc or ''} {tag or ''}".upper()
    if any(k in txt for k in ("VPSA#1", "HC-0800", "HC-800", "BLOC#1", "-800", "-801", "-802", "-805", "-810", "-811", "-830", "-831")):
        return ("612", "Área 612 · VPSA#1")
    if any(k in txt for k in ("VPSA#2", "HC-2800", "BLOC#2", "-2800", "-2801", "-2802", "-2610", "-2620", "-2630", "-2650", "-2065", "-2067", "-2069")):
        return ("613", "Área 613 · VPSA#2")
    if any(k in txt for k in ("VPSA#3", "HC-3800", "BLOC#3", "-3800", "-3801", "-3802", "-3610", "-3650", "-3067", "-3069")):
        return ("614", "Área 614 · VPSA#3")
    if any(k in txt for k in ("TC-1610", "TC-1620", "TC-1640", "DRIOX", "XL16", "XG16", "XGV16", "1610", "1611", "1612", "1620", "1621", "1622", "1640", "1641", "1642", "1649")):
        return ("610", "Área 610 · DRIOX")
    if any(k in txt for k in ("VAPORIZ", "1680", "1690", "1635", "1639")):
        return ("611", "Área 611 · Vaporizadores O2")
    if any(k in txt for k in ("SALA DE CONTROLE", "ELETROCENTRO", "1600")):
        return ("510", "Área 510 · Eletrocentro")
    if any(k in txt for k in ("MANUTEN",)):
        return ("511", "Área 511 · Área de Manutenção")
    if any(k in txt for k in ("WLR655", "TO-6500", "6550", "6551", "6552", "6500", "1401", "690", "695", "650", "630", "610", "BLOC LUBE OIL", "ESGOTO")):
        return ("600", "Área 600 · Limite de Bateria")
    return ("", "")


def _parse_zh8006_pdf(abs_pdf: str, rel_path: str, doc_code: str) -> List[Dict[str, Any]]:
    """Parse electrical/instrumentation hook-up typicals (REF-8006, rotated portrait pages)."""
    doc = pymupdf.open(long_path(abs_pdf))
    pages_out: List[Dict[str, Any]] = []
    try:
        for pno in range(1, len(doc)):
            pg = doc[pno]
            pw = pg.rect.width or 1.0
            ph = pg.rect.height or 1.0
            rm = pg.rotation_matrix if pg.rotation else pymupdf.Matrix(1, 0, 0, 1, 0, 0)
            ann: List[Tuple[float, float, float, float, str, pymupdf.Rect]] = []
            for a in (pg.annots() or []):
                c = re.sub(r"\s+", " ", (a.info or {}).get("content", "")).strip()
                if not c:
                    continue
                r = (a.rect * rm) if pg.rotation else pymupdf.Rect(a.rect)
                ann.append((r.y0, r.x0, r.y1, r.x1, c, r))
            if not ann:
                continue

            def _vis_norm(rc: pymupdf.Rect) -> Optional[List[float]]:
                nx0 = max(0.0, min(1.0, (rc.x0 - pg.rect.x0) / pw))
                ny0 = max(0.0, min(1.0, (rc.y0 - pg.rect.y0) / ph))
                nx1 = max(0.0, min(1.0, (rc.x1 - pg.rect.x0) / pw))
                ny1 = max(0.0, min(1.0, (rc.y1 - pg.rect.y0) / ph))
                if nx1 <= nx0 or ny1 <= ny0:
                    return None
                return [round(nx0, 5), round(ny0, 5), round(nx1, 5), round(ny1, 5)]

            # Extract exact CAD vector horizontal gridlines for pixel-aligned BOM boxes
            bom_hlines: List[float] = []
            tbl_x0, tbl_x1 = 62.0, 583.0
            for d in pg.get_drawings():
                dr = (d["rect"] * rm) if pg.rotation else pymupdf.Rect(d["rect"])
                if abs(dr.y1 - dr.y0) < 2.0 and (dr.x1 - dr.x0) > 400.0 and 380.0 <= dr.y0 <= 565.0:
                    tbl_x0, tbl_x1 = min(tbl_x0, dr.x0) if tbl_x0 != 62.0 else dr.x0, max(tbl_x1, dr.x1) if tbl_x1 != 583.0 else dr.x1
                    bom_hlines.append(round(dr.y0, 2))
            bom_hlines = sorted(set(bom_hlines))
            dedup_h: List[float] = []
            for yv in bom_hlines:
                if not dedup_h or (yv - dedup_h[-1]) >= 4.0:
                    dedup_h.append(yv)
            bom_hlines = dedup_h

            title = " · ".join(
                x[4] for x in sorted(ann) if x[0] < 80 and len(x[4]) > 3
            ).strip() or "TÍPICO ELÉTRICO DE INSTRUMENTAÇÃO"

            y_bom_hdr = max(
                [x[0] for x in ann if x[4].upper() == "ITEM" and x[0] > 380],
                default=534.0,
            )
            item_nums = sorted(
                [
                    (x[0], int(x[4]), x[5])
                    for x in ann
                    if x[1] < 105 and (y_bom_hdr - 200) <= x[0] < (y_bom_hdr - 5) and x[4].isdigit()
                ],
                key=lambda t: t[0],
                reverse=True,
            )
            bom_rows: List[Dict[str, Any]] = []
            for ya, ino, i_rc in item_nums:
                yc = (i_rc.y0 + i_rc.y1) / 2.0
                above = [hl for hl in bom_hlines if hl <= yc]
                below = [hl for hl in bom_hlines if hl > yc]
                if above and below and (below[0] - above[-1]) <= 36.0:
                    ry0, ry1 = above[-1] + 0.6, below[0] - 0.6
                else:
                    ry0, ry1 = ya - 6.0, ya + 10.5
                band = [x for x in ann if (ry0 - 2.0) <= ((x[0] + x[2]) / 2.0) <= (ry1 + 2.0)]
                dim = " ".join(x[4] for x in sorted(band, key=lambda t: t[1]) if 100 <= x[1] < 180).strip()
                desc = " ".join(x[4] for x in sorted(band, key=lambda t: (t[0], t[1])) if 180 <= x[1] < 405).strip()
                sap = " ".join(x[4] for x in sorted(band, key=lambda t: t[1]) if 405 <= x[1] < 485).strip()
                cod = " ".join(x[4] for x in sorted(band, key=lambda t: t[1]) if 485 <= x[1] < 540).strip()
                ger = " ".join(x[4] for x in sorted(band, key=lambda t: t[1]) if x[1] >= 540).strip()
                if not desc and not cod:
                    continue
                rc = pymupdf.Rect(tbl_x0 + 0.5, ry0, tbl_x1 - 0.5, ry1)
                bom_rows.append({
                    "item": ino,
                    "key": cod or f"ZH8006-P{pno+1}-{ino}",
                    "dim": dim,
                    "desc": desc,
                    "sap": sap,
                    "codeRaw": cod,
                    "parcial": "1 pç",
                    "geral": ger,
                    "qty": _parse_num(ger),
                    "unit": "m" if ("m" in ger.lower() and "pç" not in ger.lower()) else "pç",
                    "normBbox": _vis_norm(rc),
                    "bbox": f"{rc.x0:.1f},{rc.y0:.1f},{rc.x1:.1f},{rc.y1:.1f}",
                })

            y_bom_top = (min(hl for hl in bom_hlines if hl >= 380) - 2.0) if bom_hlines else ((min(x[0] for x in item_nums) - 12.0) if item_nums else 430.0)
            instruments: List[Dict[str, Any]] = []

            def _parse_inst_block(x_min: float, x_max: float, x_loc: float, x_pid: float, y_min: float) -> None:
                blk = sorted(
                    [x for x in ann if x_min <= x[1] < x_max and y_min <= x[0] < y_bom_top],
                    key=lambda t: (t[0], t[1]),
                )
                irows: List[List[Any]] = []
                for x in blk:
                    if irows and abs(x[0] - irows[-1][0]) <= 6.5:
                        irows[-1][1].append(x)
                    else:
                        irows.append([x[0], [x]])
                for _, grp in irows:
                    grp.sort(key=lambda t: t[1])
                    tag_items = [x for x in grp if x[1] < x_loc]
                    tag = " ".join(x[4] for x in tag_items).strip()
                    loc = " ".join(x[4] for x in grp if x_loc <= x[1] < x_pid).strip()
                    pid = " ".join(x[4] for x in grp if x[1] >= x_pid).strip()
                    if not tag or tag.upper() in ("INSTRUMENTO", "PN OU JB"):
                        continue
                    t_rc = None
                    if tag_items:
                        t_rc = pymupdf.Rect(
                            min(x[1] for x in tag_items),
                            min(x[0] for x in tag_items),
                            max(x[3] for x in tag_items),
                            max(x[2] for x in tag_items),
                        )
                    instruments.append({
                        "tag": tag,
                        "loc": loc,
                        "pid": pid,
                        "obs": "",
                        "normBbox": _vis_norm(t_rc) if t_rc else None,
                        "bbox": f"{t_rc.x0:.1f},{t_rc.y0:.1f},{t_rc.x1:.1f},{t_rc.y1:.1f}" if t_rc else "",
                    })

            # Main right-hand instrument table (x: 325..595)
            _parse_inst_block(325.0, 595.0, 400.0, 535.0, 98.0)
            # Overflow left-hand instrument table on pages like P3 (x: 65..325, y >= 280)
            has_left_tbl = any(65.0 <= x[1] < 150.0 and 280.0 <= x[0] < y_bom_top and _TAG_RE.search(x[4]) for x in ann)
            if has_left_tbl:
                _parse_inst_block(65.0, 325.0, 145.0, 275.0, 280.0)

            # Compute unit qty per instrument when geral is divisible or > instruments
            n_inst = len(instruments) or 1
            for b in bom_rows:
                q_tot = b["qty"]
                if q_tot > 0 and n_inst > 0:
                    per_u = q_tot / n_inst
                    if abs(per_u - round(per_u)) < 0.05 and round(per_u) >= 1:
                        b["parcial"] = f"{int(round(per_u))} {b['unit']}"
                    elif q_tot >= n_inst:
                        b["parcial"] = f"~{per_u:.1f} {b['unit']}"

            pages_out.append({
                "docCode": doc_code,
                "relPath": rel_path,
                "page": pno + 1,
                "title": title,
                "o2Req": False,
                "bom": bom_rows,
                "instruments": instruments,
                "notes": [],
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


# Master catalog metadata (descriptions, provenance, Lote, Planilha Base mapping, purchase recommendation, RFI notes)
_MASTER_SPEC: List[Dict[str, Any]] = [
    {"item": 1, "key": 'TUBING 1/4" x 0.035" (0.89mm)', "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.1", "code": "THT-3R60-6.35-0.89-O2 (ROLO)", "unit": "m", "o2": True, "qtdCompra": 450, "forceStatus": "FORA_SPEC",
     "desc": 'Tubing Aço Inox 316/316L sem costura, ASTM A269, 1/4" OD x 0,035" (0,89mm) em ROLOS sem emendas. Limpo p/ O2 (ASTM G93 / O2 Clean Spec).',
     "origin": "REF-8002 P13 (#1, 120m), P14 (#1, 180m), P15 (#1, 60m) e P16 (#1, 55m) + exigência de fornecimento em ROLO em Spec §8.1 (p.7).",
     "destination": "Linhas de amostragem/análise de gás do campo (tomadas de processo e cilindros ZERO/SPAN) até os painéis de analisadores K (P13), FV (P14/P15) e LO (P16).",
     "reason": "Cotação cotou 420m em BARRAS de 6m + 48 uniões SS-400-6, violando Spec §8.1 ('tubings de análise 1/4\" não devem possuir emendas, fornecidos em rolos'). Base: 415m líquidos -> 450m em rolos (margem ~8%).",
     "note": "Cotação cotou 420m em BARRAS de 6m (+5m) + 48 uniões SS-400-6. Viola Spec §8.1 (exige rolos sem emendas). Compra rec.: 450m em rolos."},
    {"item": 2, "key": 'TUBING 1/2" x 0.035" (0.89mm)', "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2", "code": "THT-3R60-12.70-0.89-O2", "unit": "m", "o2": True, "qtdCompra": 222,
     "desc": 'Tubing Aço Inox 316/316L sem costura, ASTM A269, 1/2" OD x 0,035" (0,89mm), barra 6m. Limpo p/ O2 (ASTM G93 / O2 Clean Spec).',
     "origin": "REF-8002 P5 (#1, 40m), P6 (#1, 10m), P7 (#1, 30m), P8 (#1, 30m), P9 (#1, 32m), P10 (#1, 48m) e P11 (#1, 32m).",
     "destination": "Tomadas de processo (pressão, pressão diferencial e nível em serviço O2/gás) da válvula raiz até transmissores FIT/PIT/FT/PDI/PI/LT/LI em campo.",
     "reason": "Total exato do ZH 8002 = 222m (37 barras exatas de 6m). Cotação arredondou cada folha separadamente para múltiplo de 6m e somou 228m (+6m excedentes).",
     "note": "37 barras de 6m = 222m exatos (Cotação arredondou por página p/ 228m = +6m)."},
    {"item": 3, "key": 'TUBING 1/2" x 0.049" (1.24mm)', "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2", "code": "THT-3R60-12.70-1.24-O2", "unit": "m", "o2": True, "qtdCompra": 72,
     "desc": 'Tubing Aço Inox 316/316L sem costura, ASTM A269, 1/2" OD x 0,049" (1,24mm), barra 6m. Limpo p/ O2 (ASTM G93 / O2 Clean Spec).',
     "origin": "REF-8002 P3 (#1, 51m) e P4 (#1, 20m) — parede reforçada 0,049\" para maior pressão.",
     "destination": "Tomadas de processo de alta pressão até transmissores PT-630/650/2610/2620/2630/2650 (P3) e PT/FT-800, PT/FT-3650A (P4).",
     "reason": "Total líquido do ZH 8002 = 71m -> 12 barras comerciais de 6m = 72m. Cotação arredondou por página (54m + 24m = 78m, +6m desnecessários).",
     "note": "71m líquidos -> 12 barras de 6m = 72m (Cotação arredondou por página p/ 78m = +7m)."},
    {"item": 4, "key": "SS-810-1-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-1-8-O2", "unit": "pç", "o2": True, "qtdCompra": 157,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/2" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P3–P11 (grafado SS-810-8 nos desenhos).",
     "destination": "Conexão do tubing 1/2\" OD nas tomadas 1/2\" NPT das válvulas de bloqueio, manifolds e transmissores de processo.",
     "reason": "Quantidade confere exata entre ZH 8002 (157 pçs) e cotação Cotação (157 pçs).",
     "note": "Bate exato com ZH 8002 (grafado SS-810-8 nos desenhos)."},
    {"item": 5, "key": "SS-810-1-4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-1-4-O2", "unit": "pç", "o2": True, "qtdCompra": 22, "forceStatus": "ERRO_ZH",
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/4" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P7 (#4, impresso 4 pçs), P8 (#6, 6 pçs), P10 (#2, 4 pçs) e P11 (#2, 2 pçs).",
     "destination": "Conexão do tubing 1/2\" OD nas entradas 1/4\" NPT de indicadores/transmissores de pressão diferencial (PDI-610/2610/3610/810/811 na P7; PDI/PI na P8; PI/LI/LT na P10/P11).",
     "reason": "ERRO DE SOMA NO PDF ZH 8002 P7 (RFI-04): há 5 PDIs listados na P7 x 2 conectores/PDI = 10 pçs necessárias, mas a tabela do desenho imprimiu '4' (e a Cotação copiou 4). Compra rec.: 22 pçs (+6 pçs de segurança) até confirmação cliente.",
     "note": "RFI-04 (ERRO ZH 8002 P7): 5 PDIs x 2 pçs = 10 pçs, mas desenho imprimiu 4 (Cotação copiou 4). Compra rec.: 22 pçs (ou 16 se cliente confirmar 4)."},
    {"item": 6, "key": "SS-810-3", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-3-O2", "unit": "pç", "o2": True, "qtdCompra": 37,
     "desc": 'Tê União Aço Inox 316, dupla anilha 1/2" OD. Limpo p/ O2.',
     "origin": "REF-8002 P4, P5, P8, P9, P10 e P11.",
     "destination": "Derivação de dreno/vent e equalização em tubings 1/2\" OD junto aos transmissores de processo.",
     "reason": "Quantidade confere exata entre ZH 8002 (37 pçs) e cotação Cotação (37 pçs).",
     "note": "Bate exato com ZH 8002."},
    {"item": 7, "key": "SS-810-7-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-810-7-8-O2", "unit": "pç", "o2": True, "qtdCompra": 3,
     "desc": 'Conector Fêmea Aço Inox 316, dupla anilha 1/2" OD x 1/2" NPT Fêmea. Limpo p/ O2.',
     "origin": "REF-8002 P10 (#6, 2 pçs) e P11 (#6, 1 pç).",
     "destination": "Acoplamento de tubing 1/2\" OD em conexões 1/2\" NPT macho de transmissores/manômetros dos tanques criogênicos (TC-1610/1620/1640).",
     "reason": "Quantidade confere exata entre ZH 8002 (3 pçs) e cotação Cotação (3 pçs).",
     "note": "Bate exato com ZH 8002."},
    {"item": 8, "key": "SS-8-HLN-4.00", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-8-HLN-4.00-O2", "unit": "pç", "o2": True, "qtdCompra": 7,
     "desc": 'Niple Sextavado Longo Aço Inox 316, comp. 4", 1/2" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P2 (#1, 7 pçs).",
     "destination": "Montagem direta de manômetros locais (PI-690A/B, PI-695A/B, PI-6550/6551 e demais P2) na tomada de processo.",
     "reason": "Quantidade confere exata entre ZH 8002 P2 (7 pçs) e cotação Cotação (7 pçs).",
     "note": "Bate exato com ZH 8002 P2."},
    {"item": 9, "key": "SS-8-A", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-8-A-O2", "unit": "pç", "o2": True, "qtdCompra": 7,
     "desc": 'Adaptador / União Macho-Fêmea Aço Inox 316, 1/2" NPT Fêmea x 1/2" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P2 (#2, 7 pçs).",
     "destination": "Orientação/acoplamento dos 7 manômetros locais da P2 junto ao niple SS-8-HLN-4.00.",
     "reason": "Quantidade confere exata entre ZH 8002 P2 (7 pçs) e cotação Cotação (7 pçs).",
     "note": "Bate exato com ZH 8002 P2."},
    {"item": 10, "key": "SS-8-T", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.2b", "code": "SS-8-T-O2", "unit": "pç", "o2": True, "qtdCompra": 1,
     "desc": 'Tê Fêmea Normal Aço Inox 316, 1/2" NPT Fêmea. Limpo p/ O2.',
     "origin": "REF-8002 P16 (#6, 1 pç).",
     "destination": "Derivação 1/2\" NPT na linha de amostra/vent do painel de analisador LO (P16).",
     "reason": "Quantidade confere exata entre ZH 8002 P16 (1 pç) e cotação Cotação (1 pç).",
     "note": "Bate exato com ZH 8002 P16."},
    {"item": 11, "key": "SS-400-1-4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-1-4-O2", "unit": "pç", "o2": True, "qtdCompra": 18,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/4" OD x 1/4" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P15 (#4, 12 pçs) e P16 (#4, 6 pçs).",
     "destination": "Conexão do tubing 1/4\" OD de análise/calibração nas portas 1/4\" NPT dos painéis FV (P15) e LO (P16).",
     "reason": "DIVERGÊNCIA SOLO (+100%): Cotação duplicou a quantidade e cotou 36 pçs (#46=18 + #52=18), enquanto ZH 8002 pede 12 + 6 = 18 pçs. Compra corrigida p/ 18 pçs.",
     "note": "CORRIGIDO: Cotação cotou 36 (#46=18 + #52=18) vs 18 em ZH 8002 P15(12)+P16(6) -> +18 pçs A MAIS (+100%)."},
    {"item": 12, "key": "SS-400-1-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-1-8-O2", "unit": "pç", "o2": True, "qtdCompra": 9,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/4" OD x 1/2" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P14 (#2, 6 pçs) e P16 (#3, 3 pçs).",
     "destination": "Conexão do tubing 1/4\" OD nas tomadas 1/2\" NPT das linhas de amostra dos painéis FV (P14) e LO (P16).",
     "reason": "Quantidade confere exata entre ZH 8002 (9 pçs) e cotação Cotação (9 pçs).",
     "note": "Bate exato com ZH 8002."},
    {"item": 13, "key": "SS-400-11-4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-11-4-O2", "unit": "pç", "o2": True, "qtdCompra": 8,
     "desc": 'Conector Macho para Painel (Bulkhead) Aço Inox 316, 1/4" OD x 1/4" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P15 (#2, 6 pçs) e P16 (#2, 2 pçs).",
     "destination": "Passagem de anteparo (bulkhead) na chapa externa dos painéis de analisadores FV (P15) e LO (P16) para entrada dos gases de calibração ZERO/SPAN.",
     "reason": "DIVERGÊNCIA SOLO (+75%): Cotação cotou 14 pçs (#44=6 + #50=8), enquanto ZH 8002 soma 6 + 2 = 8 pçs. Compra corrigida p/ 8 pçs.",
     "note": "CORRIGIDO: Cotação cotou 14 (#44=6 + #50=8) vs 8 em ZH 8002 P15(6)+P16(2) -> +6 pçs A MAIS (+75%)."},
    {"item": 14, "key": "SS-400-3", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-3-O2", "unit": "pç", "o2": True, "qtdCompra": 9,
     "desc": 'Tê União Aço Inox 316, dupla anilha 1/4" OD. Limpo p/ O2.',
     "origin": "REF-8002 P15 (#3, 9 pçs).",
     "destination": "Derivações de gás de calibração (ZERO/SPAN) em tubing 1/4\" OD no painel FV (P15).",
     "reason": "Quantidade confere exata entre ZH 8002 P15 (9 pçs) e cotação Cotação (9 pçs).",
     "note": "Bate exato com ZH 8002 P15."},
    {"item": 15, "key": "SS-400-7-8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-7-8-O2", "unit": "pç", "o2": True, "qtdCompra": 1,
     "desc": 'Conector Fêmea Aço Inox 316, dupla anilha 1/4" OD x 1/2" NPT Fêmea. Limpo p/ O2.',
     "origin": "REF-8002 P16 (#8, 1 pç).",
     "destination": "Conexão de tubing 1/4\" OD em bocal 1/2\" NPT macho do sistema de análise do painel LO (P16).",
     "reason": "Quantidade confere exata entre ZH 8002 P16 (1 pç) e cotação Cotação (1 pç).",
     "note": "Bate exato com ZH 8002 P16."},
    {"item": 16, "key": "SS-400-6", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.3", "code": "SS-400-6-O2", "unit": "pç", "o2": True, "qtdCompra": 10, "forceStatus": "FORA_SPEC",
     "desc": 'União Igual Aço Inox 316, dupla anilha 1/4" OD (OPCIONAL c/ rolo sem emendas). Limpo p/ O2.',
     "origin": "REF-8002 P14 (#3, 30 pçs), P15 (#7, 12 pçs) e P16 (#7, 6 pçs) — listadas no ZH supondo emenda a cada 6m.",
     "destination": "Emendas em linha de tubing 1/4\" OD entre campo e painéis FV/LO (apenas se houver necessidade pontual de manutenção).",
     "reason": "CONFLITO DE ESPECIFICAÇÃO (RFI-01): Spec §8.1 proíbe emendas em tubing 1/4\" de análise (exige rolos contínuos). Por isso reduzimos das 48 pçs cotadas pela Cotação para 10 pçs apenas como reserva técnica.",
     "note": "RFI-01: Com tubing 1/4\" em ROLO (Spec §8.1), eliminar emendas a cada 6m; manter ~10 pçs reserva (vs 48 na Cotação)."},
    {"item": 17, "key": "SS-45S8", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.X", "code": "SS-45S8-SC11", "unit": "un", "o2": True, "qtdCompra": 63,
     "desc": 'Válvula Esfera Monobloco 2 Vias Série 40, Aço Inox 316, 2500 psig, dupla anilha 1/2" OD. Limpa p/ O2 (SC-11).',
     "origin": "REF-8002 P3–P11 (63 un totais). Sem linha própria na Planilha Base.",
     "destination": "Bloqueio, dreno e vent nas tomadas de processo 1/2\" OD junto aos transmissores de pressão, vazão e nível.",
     "reason": "Quantidade confere exata entre ZH 8002 (63 un) e cotação Cotação (63 un). Necessário abrir subitem na Planilha Base.",
     "note": "Bate exato com ZH 8002 (63 un). Sem linha própria na Planilha Base."},
    {"item": 18, "key": "SS-43GS4", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.5", "code": "SS-43GS4-SC11", "unit": "un", "o2": True, "qtdCompra": 12,
     "desc": 'Válvula Esfera Monobloco 2 Vias Série 40G, Aço Inox 316, dupla anilha 1/4" OD. Limpa p/ O2 (SC-11).',
     "origin": "REF-8002 P15 (#6, 12 un) + item 1.10.3.5 da Planilha Base.",
     "destination": "Bloqueio/seleção das linhas 1/4\" OD de gases de calibração ZERO/SPAN no painel FV (P15).",
     "reason": "Quantidade confere exata entre ZH 8002 P15 (12 un) e cotação Cotação (12 un).",
     "note": "Bate exato com ZH 8002 P15 (12 un) e item 1.10.3.5 da Planilha Base."},
    {"item": 19, "key": "CHICOTE-FLEX-1/4-O2", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.4", "code": "CHICOTE-FLEX-1/4-O2", "unit": "un", "o2": True, "qtdCompra": 8,
     "desc": 'Chicote Flexível em Aço Inox 316, 1/4" NPT Fêmea x 1/4" NPT Macho. Limpo p/ O2.',
     "origin": "REF-8002 P15 (Item #5, 6 pçs) e P16 (Item #5, 2 pçs) + item 1.10.3.4 da Planilha Base. A Cotação não cotou (0) porque o desenho não trouxe código Tubing impresso.",
     "destination": "Interligação flexível dos cilindros de gás padrão (ZERO e SPAN) até o rack/bulkhead dos painéis de analisadores FV (P15) e LO (P16).",
     "reason": "Obrigatório para conectar cilindros móveis/trocáveis de calibração ao manifold rígido sem esforçar as roscas (limpo p/ O2). Base: 6 + 2 = 8 un exatas do ZH 8002.",
     "note": "FALTANDO na Cotação! Corresponde ao item 1.10.3.4 da Planilha Base (P15=6 + P16=2)."},
    {"item": 20, "key": "KFFS-N4T4-1", "lote": "A - Processo/Análise (O2)", "lp": "1.10.3.X", "code": "KFFS-N4T4-1 (O2)", "unit": "pç", "o2": True, "qtdCompra": 30,
     "desc": 'Flange Oval em Aço Inox 316, DIN 61518 x 1/2" NPT Fêmea (c/ parafusos e junta PTFE). Limpo p/ O2.',
     "origin": "REF-8002 P4 (#6, 4 pçs), P5 (#6, 4 pçs), P6 (#4, 2 pçs), P9 (#4, 8 pçs), P10 (#7, 8 pçs) e P11 (#7, 4 pçs). Omitido na Cotação por ser código DIN 61518 fora da linha padrão Tubing.",
     "destination": "Acoplamento entre o bloco/manifold 3-vias (DIN 61518) e o conector 1/2\" NPT dos transmissores de vazão/DP e nível (PT/FT-800/3650A, FIT-1401A/B, FT-6550, LT-800..6500, LI/LT-1610..1641).",
     "reason": "Sem o flange oval (com parafusos e junta PTFE limpa p/ O2) não é possível acoplar o tubing 1/2\" ao manifold/transmissor. Base: soma exata das 6 folhas = 30 pçs (RFI-02 aberto p/ confirmar escopo MEI vs Cliente).",
     "note": "FALTANDO na Cotação (30 pçs em P4/P5/P6/P9/P10/P11). RFI-02: confirmar MEI vs Cliente."},
    {"item": 21, "key": 'TUBING 1/2" x 0.049" (1.24mm) [PNEUM]', "lote": "B - Pneumático (Ar Inst.)", "lp": "1.10.3.2", "code": "SS-T8-S-049-6ME (STD)", "unit": "m", "o2": False, "qtdCompra": 90,
     "desc": 'Tubing Aço Inox 316/316L sem costura, 1/2" OD x 0,049" (1,24mm), barra 6m. Ar de instrumento (SEM limpeza O2).',
     "origin": "REF-8001 (Detalhes Típicos - Pneumático) P2 (#3, 40m), P3 (#3, 22m), P4 (#3, 8m) e P5 (#3, 20m). A Cotação pulou 100% o caderno ZH 8001 na cotação.",
     "destination": "Ramais de ar de instrumento (derivados da linha de tubo galvanizado P/TUB.) até válvulas de controle/atuadores (PIC/PV-1640A/B, PV-1611A/B, PV-1621A/B, QY-800/1622/1642/1649/2800/3800) e resfriador de painel VORTEC 737 (P5).",
     "reason": "Indispensável para alimentar atuadores pneumáticos e o Vortec. Por ser ar de instrumento, NÃO requer limpeza O2 (inox 316 padrão). Base: 40 + 22 + 8 + 20 = 90m exatos (15 barras de 6m).",
     "note": "FALTANDO 100% na Cotação! Todo o caderno ZH 8001 P2-P5 foi omitido (90m = 15 barras)."},
    {"item": 22, "key": "SS-810-1-8 [PNEUM]", "lote": "B - Pneumático (Ar Inst.)", "lp": "1.10.3.2b", "code": "SS-810-1-8 (STD)", "unit": "pç", "o2": False, "qtdCompra": 33,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/2" NPT Macho. Ar de instrumento (SEM limpeza O2).',
     "origin": "REF-8001 P2 (#1, 8 pçs), P3 (#1, 11 pçs), P4 (#1, 4 pçs) e P5 (#1, 10 pçs). Omitido na Cotação junto com todo o caderno ZH 8001.",
     "destination": "Conexão de partida do tubing pneumático 1/2\" OD (item #21) na válvula/tomada 1/2\" NPT da rede principal de ar de instrumento (P/TUB.) para os atuadores e VORTEC 737.",
     "reason": "Necessário em todos os ramais pneumáticos de ZH 8001 (sem limpeza O2). Base: soma exata 8 + 11 + 4 + 10 = 33 pçs.",
     "note": "FALTANDO 100% na Cotação (ZH 8001 P2-P5)."},
    {"item": 23, "key": "SS-810-1-4 [PNEUM]", "lote": "B - Pneumático (Ar Inst.)", "lp": "1.10.3.2b", "code": "SS-810-1-4 (STD)", "unit": "pç", "o2": False, "qtdCompra": 33,
     "desc": 'Conector Macho Aço Inox 316, dupla anilha 1/2" OD x 1/4" NPT Macho. Ar de instrumento (SEM limpeza O2).',
     "origin": "REF-8001 P2 (#2, 8 pçs), P3 (#2, 11 pçs), P4 (#2, 4 pçs) e P5 (#2, 10 pçs). Omitido na Cotação junto com todo o caderno ZH 8001.",
     "destination": "Conexão de chegada do tubing pneumático 1/2\" OD (item #21) na entrada 1/4\" NPT do filtro regulador / posicionador das válvulas PV/QY e do VORTEC 737 (filtro regulador fornecido c/ a válvula, ZH 8001 P2 Nota 3).",
     "reason": "Faz a transição direta 1/2\" OD -> 1/4\" NPT no instrumento pneumático (sem limpeza O2). Base: soma exata 8 + 11 + 4 + 10 = 33 pçs.",
     "note": "FALTANDO 100% na Cotação (ZH 8001 P2-P5)."},
    {"item": 24, "key": "MANG-SAE100R3-1.5-3M", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "MANG-SAE100R3-1.5-3M", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Mangueira Hidráulica SAE 100 R3, DN 1.1/2", comp. 3000 mm (terminais prensados JIC 37°).',
     "origin": "REF-8002 P12 (Item #1, 9 pçs). A Cotação ignorou a folha P12 inteira por se tratar de mangueiras/tubulação 1.1/2\" e 2\" fora do catálogo Tubing.",
     "destination": "Interligação flexível de purga/vent do 1º, 2º e 3º Estágio do Distance Piece (bloco dos compressores) até o coletor de 2\" da chave de fluxo e blower.",
     "reason": "Absorve vibração dos compressores na saída dos 3 estágios do Distance Piece. Base: 9 pçs exatas de 3m no ZH 8002 P12 (RFI-03 aberto: confirmar compra em Instrumentação vs Tubulação).",
     "note": "FALTANDO na Cotação — ZH 8002 P12 inteira pulada (RFI-03: Instrumentação vs Tubulação)."},
    {"item": 25, "key": "CON-FEM-JIC37-1.5-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "CON-FEM-JIC37-1.5-INOX", "unit": "pç", "o2": False, "qtdCompra": 18,
     "desc": 'Conector Fêmea Giratório Prensado 1.1/2" JIC 37° em Aço Inox 316.',
     "origin": "REF-8002 P12 (Item #2, 18 pçs). Pulado na Cotação junto com toda a folha P12.",
     "destination": "Prensado nas 2 extremidades de cada uma das 9 mangueiras SAE 100 R3 DN 1.1/2\" (item #24) do Distance Piece.",
     "reason": "Terminal giratório obrigatório para rosquear a mangueira nos adaptadores JIC 37° (item #26) sem torcê-la. Base: 2 terminais x 9 mangueiras = 18 pçs (confirmar se fornecedor da mangueira já entrega prensado).",
     "note": "FALTANDO na Cotação (ZH 8002 P12)."},
    {"item": 26, "key": "ADAPT-JIC37-NPT-1.5-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "ADAPT-JIC37-NPT-1.5-INOX", "unit": "pç", "o2": False, "qtdCompra": 18,
     "desc": 'Adaptador Macho 1.1/2" JIC 37° x 1.1/2" NPT Macho em Aço Inox 316.',
     "origin": "REF-8002 P12 (Item #3, 18 pçs). Pulado na Cotação junto com toda a folha P12.",
     "destination": "Acoplamento entre os terminais 1.1/2\" JIC 37° das 9 mangueiras (item #25) e as roscas 1.1/2\" NPT na saída dos estágios do Distance Piece e na bucha do coletor (item #27).",
     "reason": "Faz a transição obrigatória entre vedação hidráulica JIC 37° (mangueira) e rosca cônica NPT (compressor/bucha). Base: 2 por mangueira x 9 = 18 pçs exatas do ZH 8002 P12.",
     "note": "FALTANDO na Cotação (ZH 8002 P12)."},
    {"item": 27, "key": "BUCHA-RED-2BSPx1.5NPT-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "BUCHA-RED-2BSPx1.5NPT-INOX", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Bucha de Redução 2" BSP x 1.1/2" NPT em Aço Inox 316.',
     "origin": "REF-8002 P12 (Item #4, 9 pçs). Pulado na Cotação junto com toda a folha P12.",
     "destination": "Rosqueada nos tês 2\" BSP do coletor do Distance Piece (item #28) para receber o adaptador 1.1/2\" NPT (item #26) de cada mangueira.",
     "reason": "Adapta o bocal de 2\" BSP do coletor para a rosca 1.1/2\" NPT das linhas flexíveis dos estágios. Base: 9 pçs exatas do ZH 8002 P12.",
     "note": "FALTANDO na Cotação (ZH 8002 P12)."},
    {"item": 28, "key": "TE-2BSP-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "TE-2BSP-INOX", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Tê 2" BSP em Aço Inox 316.',
     "origin": "REF-8002 P12 (Item #5, 9 pçs). Pulado na Cotação junto com toda a folha P12.",
     "destination": "Coletor rígido de 2\" (item #29) que reúne as saídas de purga do 1º, 2º e 3º estágio do Distance Piece rumo à chave de fluxo e blower.",
     "reason": "Elemento de derivação de cada estágio e tomada de instrumento no coletor 2\" BSP. Base: 9 pçs exatas do ZH 8002 P12.",
     "note": "FALTANDO na Cotação (ZH 8002 P12)."},
    {"item": 29, "key": "TUBO-INOX304-2-SCH40", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "TUBO-INOX304-2-SCH40", "unit": "m", "o2": False, "qtdCompra": 12,
     "desc": 'Tubo em Aço Inox 304 SCH 40, DN 2" (barra 6m).',
     "origin": "REF-8002 P12 (Item #6, 9m). Pulado na Cotação junto com toda a folha P12.",
     "destination": "Trechos rígidos do coletor (header) de 2\" entre os tês (item #28), a chave de fluxo e o blower do Distance Piece.",
     "reason": "Estrutura principal do coletor de exaustão do Distance Piece. Base: 9m líquidos no ZH 8002 P12 -> arredondado para 12m (2 barras comerciais de 6m).",
     "note": "FALTANDO na Cotação (9m líquidos -> 12m = 2 barras)."},
    {"item": 30, "key": "BUCHA-RED-2BSPx0.5NPT-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "BUCHA-RED-2BSPx0.5NPT-INOX", "unit": "pç", "o2": False, "qtdCompra": 9,
     "desc": 'Bucha de Redução 2" BSP x 1/2" NPT em Aço Inox 316.',
     "origin": "REF-8002 P12 (Item #7, 9 pçs). Pulado na Cotação junto com toda a folha P12.",
     "destination": "Rosqueada nos tês 2\" BSP (item #28) do coletor do Distance Piece para acoplamento de tomada 1/2\" NPT (chave de fluxo / instrumentação / dreno).",
     "reason": "Redução 2\" BSP -> 1/2\" NPT exigida na montagem do coletor. Base: 9 pçs exatas do ZH 8002 P12.",
     "note": "FALTANDO na Cotação (ZH 8002 P12)."},
    {"item": 31, "key": "UNIAO-MF-2BSP-INOX", "lote": "C - Distance Piece (P12)", "lp": "1.10.3.X", "code": "UNIAO-MF-2BSP-INOX", "unit": "pç", "o2": False, "qtdCompra": 3,
     "desc": 'União Macho/Fêmea 2" BSP em Aço Inox 316.',
     "origin": "REF-8002 P12 (Item #8, 3 pçs). Pulado na Cotação junto com toda a folha P12.",
     "destination": "Pontos de desmontagem no coletor roscado 2\" BSP (item #29) junto aos 3 estágios / chave de fluxo / blower do Distance Piece.",
     "reason": "Permite montar e desmontar o coletor roscado de 2\" para manutenção sem cortar tubo. Base: 3 pçs exatas do ZH 8002 P12.",
     "note": "FALTANDO na Cotação (ZH 8002 P12)."},
    {"item": 32, "key": "CANALETA-38x38-GF-#14", "lote": "D - Proteção Mecânica", "lp": "1.10.1 / 1.10.3", "code": "CANALETA-38x38-GF-#14", "unit": "m", "o2": False, "qtdZhDefault": 400, "qtdCompra": 420,
     "desc": "Canaleta 38x38mm c/ tampa, Aço Carbono Galv. a Fogo #14/#18, p/ proteção de tubings (Spec §8.3).",
     "origin": "NÃO consta como linha BOM nos desenhos ZH (por isso não aparece nas tabelas dos PDFs) — exigência textual obrigatória em Spec §8.1 e §8.3 (p.7: 'Todos os tubings devem ser protegidos por canaletas 38x38mm'), ZH 8001 P2 Nota 2 ('perfilado 38x38mm') e ZH 8002 P3–P9/P11 Nota 1. Também ausente na planilha de eletrocalhas.",
     "destination": "Proteção mecânica ao longo do encaminhamento de todos os tubings de processo 1/2\", análise 1/4\" e ar de instrumento entre campo, transmissores e painéis (FV, K, LO).",
     "reason": "Sem canaleta 38x38mm a instalação é reprovada na inspeção cliente (Spec). Base: 798m totais de tubing (415+222+71+90m) com ~50% de agrupamento (média 2 tubings/canaleta) = 400m + 5% perda = 420m (140 barras de 3m).",
     "note": "FALTANDO na Cotação e ausente na planilha de eletrocalhas! Estimativa ~50% dos 798m de tubing agrupados."},
    {"item": 33, "key": "ACESS-CANALETA-38x38-GF", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "ACESS-CANALETA-38x38-GF", "unit": "pç", "o2": False, "qtdZhDefault": 45, "qtdCompra": 45,
     "desc": "Acessórios p/ Canaleta 38x38mm Galv. a Fogo (curvas 90/45 horiz./vert. e tês c/ tampa, Spec §8.3).",
     "origin": "NÃO consta em tabela BOM de PDF — complemento obrigatório derivado da canaleta 38x38mm (Spec §8.3, p.7) e padrão de fabricantes de perfilados/canaletas.",
     "destination": "Mudanças de direção, descidas para pedestais de transmissores e derivações ao longo dos 420m de canaleta 38x38mm (item #32).",
     "reason": "De acordo com fabricantes de canaletas e boas práticas de instrumentação, desvios de rota exigem curvas e tês próprios com tampa para preservar o raio mínimo de curvatura sem amassar o tubing. Base: ~1 acessório a cada 9–10m (420m ≈ 45 pçs).",
     "note": "Complemento obrigatório Spec §8.3."},
    {"item": 34, "key": "TALA-PARAF-LENTILHA-38x38", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "TALA-PARAF-LENTILHA-38x38", "unit": "cj", "o2": False, "qtdZhDefault": 150, "qtdCompra": 160,
     "desc": "Conjunto Tala de Junção + Parafusos Cabeça Lentilha p/ Canaleta 38x38mm (Spec §8.3).",
     "origin": "NÃO consta em tabela BOM de PDF — exigido explicitamente em texto em Spec §8.3 (p.7: 'Devem ser fixadas por parafusos cabeça lentilha em todos os suportes utilizados').",
     "destination": "Emendas entre barras de 3m da canaleta 38x38mm (item #32), acoplamento dos acessórios (#33) e fixação interna da canaleta nos suportes (#35).",
     "reason": "O parafuso cabeça lentilha (liso internamente) evita que pontas de rosca ou cabeças sextavadas risquem/amasse o tubing inox dentro da canaleta. Base: 420m / 3m = 140 barras -> ~150 emendas/fixações + reserva = 160 cj.",
     "note": "Exigido explicitamente em Spec §8.3."},
    {"item": 35, "key": "SUP-CANALETA-38x38-GF", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "SUP-CANALETA-38x38-GF", "unit": "cj", "o2": False, "qtdZhDefault": 140, "qtdCompra": 140,
     "desc": "Suporte / Mão-Francesa Galv. a Fogo c/ chumbadores e vergalhões p/ Canaleta 38x38mm.",
     "origin": "NÃO consta em tabela BOM de PDF — escopo contratual em Spec p.3 ('Confecção e instalação de suportes de todos os instrumentos, eletrodutos e eletrocalhas') + padrão WM-PA-470 (p.4).",
     "destination": "Sustentação mecânica dos 420m de canaleta 38x38mm (item #32) em pipe-racks, vigas metálicas e paredes ao longo do trajeto dos tubings.",
     "reason": "A canaleta 38x38mm não pode ficar em balanço; exige suportação rígida a cada ~3m (ou 1,5m em trechos pesados). Base: 420m / 3m = 140 conjuntos (mão-francesa/perfilado + chumbadores/vergalhões).",
     "note": "Spec §8.3 + WM-PA-470."},
    {"item": 36, "key": "PLACA-ID-TUBING-ANALISE", "lote": "F - Complementos & O2", "lp": "1.10.1 / 1.10.3", "code": "PLACA-ID-TUBING-ANALISE", "unit": "un", "o2": False, "qtdZhDefault": 150, "qtdCompra": 160,
     "desc": 'Placa/Etiqueta "TUBINGS DE ANÁLISE" a cada 3m e entradas de salas/painéis (Spec p.6).',
     "origin": "NÃO consta em tabela BOM de PDF — exigência explícita em Spec p.6 ('IDENTIFICAÇÃO DAS ELETROCALHAS: Eletrocalha e canaletas 38x38mm de tubings: TUBINGS DE ANÁLISE — inserida a cada 3 metros e próxima de todas as entradas em salas e painéis').",
     "destination": "Aplicada na face externa (visível a 2m) dos 420m de canaleta 38x38mm e nas chegadas às salas/painéis de analisadores (FV, K, LO).",
     "reason": "Obrigatória para aprovação de segurança e comissionamento do cliente (diferencia linhas de gás/O2 de infraestrutura elétrica). Base: 420m / 3m = 140 un + ~20 entradas de salas/painéis = 160 un.",
     "note": "Obrigatório Spec p.6."},
    {"item": 37, "key": "ABRAC-TUBING-1/4-1/2", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "ABRAC-TUBING-1/4-1/2", "unit": "un", "o2": False, "qtdZhDefault": 300, "qtdCompra": 320,
     "desc": 'Abraçadeira / Grampo de fixação p/ Tubing 1/4" e 1/2" OD (inclinação mínima 1:12, ZH 8002 P3 Nota 3).',
     "origin": "NÃO consta em tabela BOM de PDF — item complementar derivado de ZH 8002 P3–P9/P11 Nota 3 ('Em trechos horizontais os tubings deverão ter inclinação mínima de 1:12') e recomendação de fabricantes (fabricante) para suportação de tubings 1/4\" e 1/2\".",
     "destination": "Fixação mecânica dos 798m de tubing inox (1/4\" e 1/2\") no interior/saída das canaletas 38x38mm, pedestais de campo e chegadas aos transmissores/painéis.",
     "reason": "Evita vibração e fadiga nas conexões dupla anilha e garante a inclinação contínua 1:12 exigida no ZH 8002 (evitando bolsões de condensado/gás). Base: ~1 grampo a cada 2,5m médios (798m -> ~300 un + reserva = 320 un).",
     "note": "Fixação mecânica de tubings."},
    {"item": 38, "key": "PEDESTAL-INST-2-GF", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "PEDESTAL-INST-2-GF", "unit": "cj", "o2": False, "qtdZhDefault": 50, "qtdCompra": 50,
     "desc": 'Pedestal / Suporte de Instrumento em Tubo 2" SCH40 Galv. a Fogo (h=1,5m, chapa base e U-bolt 2", WM-PA-469).',
     "origin": "NÃO consta em tabela BOM de PDF — escopo contratual em Spec p.3 ('Confecção e instalação de suportes de todos os instrumentos') e p.4 (padrão WM-PA-469: Suporte para Instrumento - Detalhes).",
     "destination": "Sustentação em campo dos ~50 transmissores remotos listados em ZH 8002 P3–P11 (PT, PIT, PDI, FIT, FT, LT, LI) instalados fora da tubulação principal.",
     "reason": "Os transmissores fornecidos pelo cliente vêm apenas com abraçadeira/suporte de acoplamento para tubo 2\", mas o pedestal de piso/estrutura (tubo 2\" SCH40 h=1,5m + chapa base + U-bolt) é de fornecimento da montadora. Base: contagem de transmissores remotos no ZH 8002 ≈ 50 cj.",
     "note": "Spec p.3-4 (~50 transmissores de campo)."},
    {"item": 39, "key": "FITA-PTFE-O2-12MM", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "FITA-PTFE-O2-12MM", "unit": "rl", "o2": True, "qtdZhDefault": 35, "qtdCompra": 40,
     "desc": "Fita Veda-Rosca PTFE Alta Densidade certificada p/ Oxigênio (isenta de óleo/graxa, ASTM G93, 12mmx10m).",
     "origin": "NÃO consta em tabela BOM de PDF — consumível obrigatório pela norma de serviço O2 (O2 Clean Spec / ASTM G93, citada nas notas de ZH 8002 P3–P16 e Spec §8.1) e recomendação do fabricante (fabricante) para vedação de roscas NPT.",
     "destination": "Vedação de todas as ~250+ roscas cônicas NPT do Lote A (SS-810-1-8, SS-810-1-4, SS-810-7-8, SS-8-HLN, SS-8-A, SS-400-1-4/1-8/11-4, KFFS-N4T4-1, chicotes).",
     "reason": "Fita veda-rosca comum contém óleos/resíduos que geram risco crítico de ignição em Oxigênio; somente PTFE de alta densidade certificado isento de óleo é aceito. Base: ~250+ roscas (~7 roscas/rolo + margem) = 35–40 rolos.",
     "note": "Obrigatória p/ ~250+ roscas NPT do Lote A."},
    {"item": 40, "key": "SS-810-SET-O2", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "SS-810-SET-O2 (FERRULES 1/2)", "unit": "cj", "o2": True, "qtdZhDefault": 25, "qtdCompra": 25,
     "desc": 'Jogo de Anilhas Sobressalentes (ferrules) Aço Inox 316 p/ 1/2" OD. Limpo p/ O2.',
     "origin": "NÃO consta em tabela BOM de PDF — sobressalente técnico recomendado pelo fabricante (Tubing) para montagem de campo de conexões dupla anilha 1/2\" OD limpas p/ O2.",
     "destination": "Reposição de anilhas dianteira/traseira nas ~280 pontas de conexão 1/2\" OD dos conectores e válvulas do Lote A (SS-810-1-8, SS-810-1-4, SS-810-3, SS-810-7-8, SS-45S8).",
     "reason": "De acordo com o fabricante (Tubing), a anilha crava permanentemente no tubing no primeiro aperto; qualquer corte errado, ajuste de comprimento ou re-montagem exige jogo novo de anilhas (evitando perder o corpo do conector inteiro). Base: reserva técnica ~10% = 25 cj.",
     "note": "Reserva técnica ~10%."},
    {"item": 41, "key": "SS-400-SET-O2", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "SS-400-SET-O2 (FERRULES 1/4)", "unit": "cj", "o2": True, "qtdZhDefault": 15, "qtdCompra": 15,
     "desc": 'Jogo de Anilhas Sobressalentes (ferrules) Aço Inox 316 p/ 1/4" OD. Limpo p/ O2.',
     "origin": "NÃO consta em tabela BOM de PDF — sobressalente técnico recomendado pelo fabricante (Tubing) para conexões dupla anilha 1/4\" OD limpas p/ O2.",
     "destination": "Reposição de anilhas nas conexões 1/4\" OD das linhas de análise e calibração (SS-400-1-4/1-8/11-4/3/7-8/6 e SS-43GS4 nos painéis FV, K, LO).",
     "reason": "Mesmo critério do fabricante (Tubing): anilhas 1/4\" são de uso único após cravação e evitam parada de montagem/comissionamento em ajustes de campo. Base: reserva técnica ~10% = 15 cj.",
     "note": "Reserva técnica ~10%."},
    {"item": 42, "key": "SNOOP-O2-DETECTOR", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "SNOOP-O2-DETECTOR", "unit": "fr", "o2": True, "qtdZhDefault": 6, "qtdCompra": 6,
     "desc": "Solução Detectora de Vazamento compatível com Oxigênio (isenta de óleo, 236 ml, tipo Snoop).",
     "origin": "NÃO consta em tabela BOM de PDF — consumível de comissionamento exigido pela prática de limpeza O2 (ASTM G93 / O2 Clean Spec) e fabricante (Tubing Snoop / Real Cool Snoop).",
     "destination": "Teste de estanqueidade (pressurização com N2/ar seco) em todas as conexões dupla anilha e roscas NPT dos Lotes A e B antes da partida da unidade.",
     "reason": "Detergente/sabão comum contamina o aço inox com cloretos e óleos (proibido em serviço de Oxigênio). Solução tipo Snoop é certificada isenta de óleo e não corrosiva. Base: 6 frascos de 236 ml para as equipes de teste.",
     "note": "Comissionamento / teste de estanqueidade O2."},
    {"item": 43, "key": "TAG-INOX-TUBING", "lote": "F - Complementos & O2", "lp": "1.10.3", "code": "TAG-INOX-TUBING", "unit": "un", "o2": False, "qtdZhDefault": 160, "qtdCompra": 160,
     "desc": "Plaqueta de Identificação de TAG em Aço Inox 316 gravada c/ arame/abraçadeira inox p/ tubings.",
     "origin": "NÃO consta em tabela BOM de PDF — complemento de rastreabilidade derivado de Spec p.3/p.5–6 (identificação de instrumentação de campo e chegadas em painéis).",
     "destination": "Fixada com arame/abraçadeira inox nas 2 pontas (tomada de campo + chegada no transmissor/painel FV, K, LO) dos ~80 circuitos de tubing de ZH 8001 e ZH 8002.",
     "reason": "Como vários tubings correm agrupados na mesma canaleta 38x38mm, a plaqueta inox evita inversão de tomada (ex.: alta/baixa pressão em DP ou gás ZERO/SPAN) na montagem e manutenção. Base: ~80 linhas x 2 extremidades = 160 un.",
     "note": "Identificação nas extremidades (campo + painel)."},
    {"item": 44, "key": "BY_CLIENT", "lote": "E - Somente Montagem (Cliente)", "lp": "1.10.3 (MO)", "code": "BY_CLIENT (MANIFOLD 3-VIAS)", "unit": "un", "o2": False, "qtdZhDefault": 13, "qtdCompra": 0, "forceStatus": "OWNER",
     "desc": "Válvula Manifold 3 Vias em Aço Inox 316, DIN 61518 — FORNECIMENTO CLIENTE (somente montagem).",
     "origin": "REF-8002 P4 (#5), P5 (#5), P6 (#2), P7 (#3) e P8 (#3) — explicitamente marcado 'P/OWNER' na coluna de código.",
     "destination": "Montado diretamente nos transmissores de vazão e pressão diferencial (PT/FT-800/3650A, FIT-1401A/B, FT-6550, PDI-610..3650).",
     "reason": "NÃO COMPRAR (Qtd Compra = 0): material de fornecimento direto do cliente. Listado apenas para rastreabilidade e previsão de HH de montagem mecânica (13 un).",
     "note": "Não comprar (marcado como fornecimento cliente em ZH 8002 P4-P8). Prever apenas HH de montagem."},
]


def build_hookup_audit(
    conn: sqlite3.Connection,
    proj_dir: str,
) -> Optional[Dict[str, Any]]:
    """Auto-discover ZH 8001/8002 + Cotação quote PDF and build the structured hookup audit."""
    zh_rows = conn.execute(
        """
        SELECT rel_path, doc_code FROM files
        WHERE is_latest = 1 AND lower(ext) = '.pdf'
          AND (upper(rel_path) LIKE '%ZH 8001%' OR upper(rel_path) LIKE '%ZH 8002%' OR upper(rel_path) LIKE '%ZH 8006%')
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
        up = rp.upper()
        k = "ZH 8001" if "8001" in up else ("ZH 8006" if "8006" in up else "ZH 8002")
        if k not in zh_docs or "RECEBIDOS_ONEDRIVE" in up:
            zh_docs[k] = (rp, dc)

    # Locate Cotação / Tubing quote PDF (verify it actually contains tubing/conexões codes, not a transformer quote!)
    solo_rel: Optional[str] = None
    solo_abs: Optional[str] = None
    cand_pdfs: List[Tuple[str, str]] = []
    for qr in conn.execute(
        """
        SELECT rel_path FROM files
        WHERE lower(ext) = '.pdf' AND (upper(rel_path) LIKE '%COTAC%' OR upper(rel_path) LIKE '%QUOTE%' OR upper(rel_path) LIKE '%PROPOSTA%' OR upper(rel_path) LIKE '%RFQ%')
        ORDER BY is_latest DESC, rel_path
        """
    ).fetchall():
        cp = strip_long_path(os.path.abspath(os.path.join(proj_dir, qr["rel_path"])))
        if os.path.exists(long_path(cp)):
            cand_pdfs.append((qr["rel_path"], cp))
    cot_dir = os.path.join(proj_dir, "02 - Cotacoes e Materiais", "Cotacoes")
    if os.path.isdir(long_path(cot_dir)):
        for fn in sorted(os.listdir(long_path(cot_dir))):
            if fn.lower().endswith(".pdf"):
                cp = strip_long_path(os.path.abspath(os.path.join(cot_dir, fn)))
                rp_c = os.path.relpath(cp, proj_dir)
                if not any(x[1] == cp for x in cand_pdfs):
                    cand_pdfs.insert(0, (rp_c, cp))
    for rp_c, cp in cand_pdfs:
        try:
            d_chk = pymupdf.open(long_path(cp))
            p1_txt = (d_chk[0].get_text("text") or "") if len(d_chk) else ""
            d_chk.close()
            if re.search(r"THT-3R60|SS-810|SS-45S8|SS-8-HLN", p1_txt, re.I):
                solo_rel = rp_c
                solo_abs = cp
                break
        except Exception:
            continue

    # Parse ZH 8001, ZH 8002 (tubing/process) & ZH 8006 (electrical typicals)
    all_zh_pages: List[Dict[str, Any]] = []
    zh8006_pages: List[Dict[str, Any]] = []
    zh_by_key: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    zh_qty_by_key: Dict[str, float] = defaultdict(float)
    zh_areas_by_key: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))

    for k in sorted(zh_docs.keys()):
        rp, dc = zh_docs[k]
        abs_p = strip_long_path(os.path.abspath(os.path.join(proj_dir, rp)))
        if not os.path.exists(long_path(abs_p)):
            continue
        if "8006" in k:
            zh8006_pages.extend(_parse_zh8006_pdf(abs_p, rp, dc))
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

    # Parse Cotação PDF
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
            "qtdBase": q_lp,
            "qtdZh": round(q_zh, 2),
            "delta": delta,
            "qtdCompra": spec["qtdCompra"],
            "status": status,
            "note": spec["note"],
            "origin": spec.get("origin", ""),
            "destination": spec.get("destination", ""),
            "reason": spec.get("reason", ""),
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
        if "8006" in k:
            if not zh8006_pages:
                continue
            sheet_pages = []
            for pg_obj in sorted(zh8006_pages, key=lambda x: x["page"]):
                spots = []
                for b in pg_obj["bom"]:
                    if not b.get("normBbox"):
                        continue
                    spots.append({
                        "tag": b["codeRaw"] or f"#{b['item']}",
                        "kind": "hookup",
                        "status": "OK",
                        "meaning": f"{b['desc']} ({b['dim']}) · Qtd={b['geral']}",
                        "normBbox": b["normBbox"],
                        "bbox": b["bbox"],
                    })
                for ins in pg_obj["instruments"]:
                    if not ins.get("normBbox") or not ins.get("tag") or ins["tag"] == "-":
                        continue
                    m_tg = _TAG_RE.search(ins["tag"])
                    sp_lbl = m_tg.group(0).upper() if m_tg else ins["tag"].upper()
                    spots.append({
                        "tag": sp_lbl,
                        "kind": "inst",
                        "status": "OK",
                        "meaning": f"Típico elétrico ({ins.get('loc') or pg_obj.get('title', '')})",
                        "normBbox": ins["normBbox"],
                        "bbox": ins["bbox"],
                    })
                sheet_pages.append({"page": pg_obj["page"], "hotspots": spots})
            p2d_docs.append({
                "rel_path": rp,
                "doc_code": dc,
                "doc_title": "DETALHES TÍPICOS - ELÉTRICO / INSTRUMENTAÇÃO",
                "p2dGroup": "03 · Típicos & Cotação (Tubing / Hook-up)",
                "targetMaxDim": 2400.0,
                "pagesSpec": sheet_pages,
            })
            continue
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
                    "meaning": f"{b['desc']} · ZH={b['geral']}" + (f" · Cotação={hk['qtdSolo']:g}" if hk else ""),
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
                "meaning": f"Cotação #{s['itemNo']} ({s['codeRaw']}): Qtd={s['qty']:g}" + (f" · ZH={hk['qtdZh']:g} · Δ={hk['delta']:+g}" if hk else ""),
                "normBbox": s["normBbox"],
                "bbox": s["bbox"],
            })
        p2d_docs.append({
            "rel_path": solo_rel,
            "doc_code": "COTAÇÃO (Tubing)",
            "doc_title": "Cotação de Tubing / Conexões — itens cotados",
            "p2dGroup": "03 · Típicos & Cotação (Tubing / Hook-up)",
            "targetMaxDim": 2200.0,
            "pagesSpec": [{"page": p, "hotspots": solo_by_pg[p]} for p in sorted(solo_by_pg.keys())],
        })

    # Build per-sensor / device technical dossier keyed by normalized TAG
    sensor_dossier: Dict[str, Dict[str, Any]] = {}

    def _register_sensor_typical(pg_obj: Dict[str, Any], short_doc: str, kind_lbl: str, default_title: str) -> None:
        pg_bom = []
        for b in pg_obj["bom"]:
            hk = item_by_key.get(b["key"])
            pg_bom.append({
                "item": b["item"],
                "code": hk["code"] if hk else (b.get("codeRaw") or b["key"]),
                "memCode": b.get("codeRaw") or "",
                "desc": b["desc"],
                "dim": b["dim"],
                "parcial": b.get("parcial") or "",
                "geral": b.get("geral") or "",
                "o2Clean": bool(hk["o2Clean"]) if hk else bool(pg_obj.get("o2Req")),
                "hookupItem": hk["item"] if hk else None,
            })
        for ins in pg_obj["instruments"]:
            raw_tg = (ins.get("tag") or "").strip()
            if not raw_tg or raw_tg == "-":
                continue
            loc = (ins.get("loc") or "").strip()
            pid = (ins.get("pid") or "").strip()
            obs = (ins.get("obs") or "").strip()
            if not pid and obs and re.search(r"FP\s*\d|P&ID", obs, re.I):
                pid = obs
            for tk in _expand_tag_keys(raw_tg):
                entry = sensor_dossier.setdefault(tk, {
                    "rawTags": [],
                    "locacao": "",
                    "areaCode": "",
                    "areaLabel": "",
                    "pid": "",
                    "o2Clean": False,
                    "typicals": [],
                })
                if raw_tg not in entry["rawTags"]:
                    entry["rawTags"].append(raw_tg)
                if loc and loc != "-" and not entry["locacao"]:
                    entry["locacao"] = loc
                if not entry["areaCode"]:
                    ac, al = _infer_area_from_locacao(loc, raw_tg)
                    if ac:
                        entry["areaCode"] = ac
                        entry["areaLabel"] = al
                if pid and pid != "-" and not entry["pid"]:
                    entry["pid"] = pid
                if pg_obj.get("o2Req"):
                    entry["o2Clean"] = True
                # Avoid duplicating same (shortDoc, page)
                if not any(t["shortDoc"] == short_doc and t["page"] == pg_obj["page"] for t in entry["typicals"]):
                    entry["typicals"].append({
                        "kind": kind_lbl,
                        "shortDoc": short_doc,
                        "docCode": pg_obj["docCode"],
                        "relPath": pg_obj["relPath"],
                        "page": pg_obj["page"],
                        "title": pg_obj.get("title") or default_title,
                        "o2Req": bool(pg_obj.get("o2Req")),
                        "bom": pg_bom,
                    })

    for pg_obj in all_zh_pages:
        is_pneum = "8001" in (pg_obj.get("docCode") or "") or "8001" in (pg_obj.get("relPath") or "")
        _register_sensor_typical(
            pg_obj,
            "ZH 8001" if is_pneum else "ZH 8002",
            "Pneumático" if is_pneum else "Processo",
            "Típico Pneumático (Ar de Instrumento)" if is_pneum else "Típico de Processo / Tubing",
        )
    for pg_obj in zh8006_pages:
        _register_sensor_typical(
            pg_obj,
            "ZH 8006",
            "Elétrico",
            "Típico Elétrico / Instrumentação",
        )

    return {
        "summary": {
            "totalItems": len(audit_items),
            "okCount": counts["OK"],
            "missingCount": counts["FALTANDO"],
            "overOrSpecCount": counts["A_MAIS"] + counts["FORA_SPEC"] + counts["ERRO_ZH"],
            "ownerCount": counts["OWNER"],
            "sensorDossierCount": len(sensor_dossier),
            "vendorQuoteRelPath": solo_rel or "",
            "zhDocs": [{"shortDoc": k, "docCode": v[1], "relPath": v[0]} for k, v in sorted(zh_docs.items())],
        },
        "items": audit_items,
        "sensorDossier": sensor_dossier,
        "p2dDocs": p2d_docs,
    }
