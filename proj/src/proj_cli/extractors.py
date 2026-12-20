"""Pure-Python/PyMuPDF extractors for PDF (+SHX annots & OCR fallback), XLSX/XLSM, DOCX, and entity recognition."""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import pymupdf

from .paths import DOC_CODE_RE, long_path

# ISA / instrumentation / cable / panel / JB tag patterns
TAG_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("doc_ref", DOC_CODE_RE),
    (
        "cable_tag",
        re.compile(
            r"\b(?:CFO|MCBP|MCSP|CSUV|CBP|CSP|CP\d)[A-Z0-9\(\)\-\./]{2,30}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "inst_tag",
        re.compile(
            r"\b(?:(?:PNL|JBE|JBD|JB|MCC|SK)-[A-Z]{1,4}\d{3,5}[A-Z]?|[A-Z]{2,5}-\d{3,5}[A-Z0-9/\-]{0,6}|(?:JB|JBE|JBD|SK|PNL|MCC|EL|ES|PT|PIT|TT|TIT|FT|FIT|LT|LIT|AT|AIT|XV|FV|PV|TV|LV|PSV|PRV|PI|TI|LI|FI|ZSC|ZSO|ZS|HV|SV|SDV|BDV|YIC|UIC|GC|AE|FE|TE|LE|PE|TSH|PSH|LSH|FSH|TSL|PSL|LSL|FSL)[-_]?\d{3,5}[A-Z]?)\b"
        ),
    ),
]

# Filter obvious false positives from generic tag regex
TAG_STOP = {
    "ISO-9001", "ISO-14001", "IEC-60", "NBR-5410", "ABNT-NBR",
    "EMISSAO-A", "EMISSAO-B", "REV-0", "REV-1", "REV-2",
}


def extract_entities_from_text(text: str) -> List[Tuple[str, str]]:
    """Return unique (kind, value) entity pairs found in a text chunk."""
    found: List[Tuple[str, str]] = []
    seen = set()
    for kind, pat in TAG_PATTERNS:
        for m in pat.finditer(text):
            val = re.sub(r"\s+", " ", m.group(0).strip()).upper()
            if len(val) < 4 or val in TAG_STOP:
                continue
            key = (kind, val)
            if key not in seen:
                seen.add(key)
                found.append(key)
    return found


def _merge_adjacent_rects(rects: List[pymupdf.Rect], margin: float = 6.0) -> List[pymupdf.Rect]:
    """Iteratively merge overlapping or touching rects (within margin pt) into union rects."""
    merged: List[pymupdf.Rect] = [pymupdf.Rect(r) for r in rects]
    changed = True
    while changed and len(merged) > 1:
        changed = False
        out: List[pymupdf.Rect] = []
        used = [False] * len(merged)
        for i, ri in enumerate(merged):
            if used[i]:
                continue
            cur = pymupdf.Rect(ri)
            used[i] = True
            for j in range(i + 1, len(merged)):
                if used[j]:
                    continue
                rj = merged[j]
                if (
                    cur.x0 - margin <= rj.x1
                    and cur.x1 + margin >= rj.x0
                    and cur.y0 - margin <= rj.y1
                    and cur.y1 + margin >= rj.y0
                ):
                    cur |= rj
                    used[j] = True
                    changed = True
            out.append(cur)
        merged = out
    return merged


def _find_ocr_engine() -> Tuple[Optional[str], Optional[Any]]:
    """Detect available OCR engine: returns ('pytesseract', module), ('tesseract_cli', path), or (None, None)."""
    tesseract_bin = shutil.which("tesseract")
    try:
        import pytesseract  # type: ignore[import-not-found]
        if tesseract_bin or shutil.which(getattr(getattr(pytesseract, "pytesseract", None), "tesseract_cmd", "tesseract")):
            return "pytesseract", pytesseract
    except Exception:
        pass
    if tesseract_bin:
        return "tesseract_cli", tesseract_bin
    return None, None


def _run_ocr_on_page(page: pymupdf.Page, engine_kind: str, engine_handle: Any, dpi: int = 200) -> str:
    """Run OCR on a single rendered PDF page and return extracted text."""
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    png_bytes = pix.tobytes("png")
    if engine_kind == "pytesseract":
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(png_bytes)) as img:
            return (engine_handle.image_to_string(img) or "").strip()

    if engine_kind == "tesseract_cli":
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tf.write(png_bytes)
            tmp_png = tf.name
        try:
            proc = subprocess.run(
                [str(engine_handle), tmp_png, "stdout", "--psm", "6"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.returncode == 0:
                return (proc.stdout or "").strip()
            return ""
        finally:
            try:
                os.remove(tmp_png)
            except OSError:
                pass
    return ""


def _extract_pdf_doc(doc: pymupdf.Document, *, ocr_fallback: bool = True) -> Dict[str, Any]:
    """Extract PDF page text, AutoCAD SHX annotations, and optional OCR fallback for scanned PDFs."""
    chunks: List[Dict[str, Any]] = []
    entities: List[Dict[str, Any]] = []
    page_count = len(doc)
    annot_count = 0
    total_text_chars = 0

    for pno in range(page_count):
        page = doc[pno]
        page_num = pno + 1
        txt = (page.get_text("text") or "").strip()
        if txt:
            total_text_chars += len(txt)
            chunks.append(
                {
                    "kind": "pdf_text",
                    "location": f"p.{page_num}",
                    "page": page_num,
                    "row_num": None,
                    "bbox": None,
                    "text": txt,
                }
            )
            for ekind, eval_ in extract_entities_from_text(txt):
                entities.append(
                    {
                        "kind": ekind,
                        "value": eval_,
                        "location": f"p.{page_num}",
                        "page": page_num,
                        "bbox": None,
                    }
                )

        # Extract AutoCAD SHX / PDF annotations with exact coordinates
        # AutoCAD PDFSHX often emits 2 touching annots per label (main box + trailing char/icon).
        # Group by exact text and merge touching/overlapping rects within 6 pt.
        annots_by_text: Dict[str, List[pymupdf.Rect]] = {}
        annots = page.annots()
        if annots:
            for a in annots:
                info = a.info or {}
                content = (info.get("content") or "").strip()
                if not content:
                    continue
                annots_by_text.setdefault(content, []).append(pymupdf.Rect(a.rect))

        for content, rects in annots_by_text.items():
            for r in _merge_adjacent_rects(rects, margin=6.0):
                bbox_str = f"{r.x0:.1f},{r.y0:.1f},{r.x1:.1f},{r.y1:.1f}"
                annot_count += 1
                chunks.append(
                    {
                        "kind": "pdf_annot",
                        "location": f"p.{page_num}:annot",
                        "page": page_num,
                        "row_num": None,
                        "bbox": bbox_str,
                        "text": content,
                    }
                )
                for ekind, eval_ in extract_entities_from_text(content):
                    entities.append(
                        {
                            "kind": ekind,
                            "value": eval_,
                            "location": f"p.{page_num}:annot",
                            "page": page_num,
                            "bbox": bbox_str,
                        }
                    )

    ocr_status = "not_needed"
    if page_count > 0 and total_text_chars == 0 and annot_count == 0:
        if not ocr_fallback:
            ocr_status = "skipped_no_engine"
        else:
            engine_kind, engine_handle = _find_ocr_engine()
            if not engine_kind:
                ocr_status = "skipped_no_engine"
            else:
                ocr_status = "applied"
                for pno in range(page_count):
                    page_num = pno + 1
                    try:
                        ocr_txt = _run_ocr_on_page(doc[pno], engine_kind, engine_handle)
                    except Exception:
                        ocr_txt = ""
                    if not ocr_txt:
                        continue
                    chunks.append(
                        {
                            "kind": "pdf_ocr",
                            "location": f"p.{page_num}:ocr",
                            "page": page_num,
                            "row_num": None,
                            "bbox": None,
                            "text": ocr_txt,
                        }
                    )
                    for ekind, eval_ in extract_entities_from_text(ocr_txt):
                        entities.append(
                            {
                                "kind": ekind,
                                "value": eval_,
                                "location": f"p.{page_num}:ocr",
                                "page": page_num,
                                "bbox": None,
                            }
                        )

    return {
        "pages": page_count,
        "annots": annot_count,
        "ocr_status": ocr_status,
        "chunks": chunks,
        "entities": entities,
    }


def extract_pdf(path: str, *, ocr_fallback: bool = True) -> Dict[str, Any]:
    """Extract PDF page text AND AutoCAD SHX annotations with optional OCR fallback."""
    lp = long_path(path)
    doc = pymupdf.open(lp)
    try:
        return _extract_pdf_doc(doc, ocr_fallback=ocr_fallback)
    finally:
        doc.close()


def extract_pdf_bytes(data: bytes, *, ocr_fallback: bool = True) -> Dict[str, Any]:
    """Extract PDF directly from in-memory bytes (used for safe .zip transmittal indexing)."""
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        return _extract_pdf_doc(doc, ocr_fallback=ocr_fallback)
    finally:
        doc.close()


def _col_letters_to_idx(ref: str) -> int:
    col = 0
    for ch in ref:
        if ch.isalpha():
            col = col * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return max(0, col - 1)


def _read_xlsx_sheets_from_zip(z: zipfile.ZipFile) -> List[Tuple[str, List[Tuple[int, List[str]]]]]:
    """Read all sheets from an open XLSX/XLSM ZipFile object."""
    ns = {
        "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    }
    out: List[Tuple[str, List[Tuple[int, List[str]]]]] = []
    names = set(z.namelist())
    shared: List[str] = []
    if "xl/sharedStrings.xml" in names:
        ss_root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in ss_root.findall("m:si", ns):
            shared.append("".join(t.text or "" for t in si.findall(".//m:t", ns)))

    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return out

    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    rmap = {r.attrib["Id"]: r.attrib["Target"] for r in rels}

    for sh in wb.findall(".//m:sheet", ns):
        sname = sh.attrib.get("name", "Sheet")
        rid = sh.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
        tgt = rmap.get(rid, "")
        if not tgt:
            continue
        tgt_norm = tgt.lstrip("/")
        if not tgt_norm.startswith("xl/"):
            tgt_norm = "xl/" + tgt_norm
        if tgt_norm not in names:
            continue

        sr = ET.fromstring(z.read(tgt_norm))
        rows_out: List[Tuple[int, List[str]]] = []
        for row in sr.findall(".//m:sheetData/m:row", ns):
            rnum = int(row.attrib.get("r", "0") or "0")
            cells_map: Dict[int, str] = {}
            max_col = -1
            for c in row.findall("m:c", ns):
                ctype = c.attrib.get("t", "")
                cref = c.attrib.get("r", "")
                cidx = _col_letters_to_idx(cref) if cref else (max_col + 1)
                val = ""
                if ctype == "s":
                    v = c.find("m:v", ns)
                    if v is not None and v.text and v.text.isdigit():
                        idx = int(v.text)
                        if 0 <= idx < len(shared):
                            val = shared[idx]
                elif ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c.findall(".//m:t", ns))
                else:
                    v = c.find("m:v", ns)
                    if v is not None and v.text is not None:
                        val = v.text
                val = val.strip()
                if val:
                    cells_map[cidx] = val
                    if cidx > max_col:
                        max_col = cidx
            if cells_map:
                row_vals = [cells_map.get(i, "") for i in range(max_col + 1)]
                rows_out.append((rnum, row_vals))
        out.append((sname, rows_out))
    return out


def read_xlsx_sheets(path: str) -> List[Tuple[str, List[Tuple[int, List[str]]]]]:
    """Read all sheets of an .xlsx/.xlsm file using stdlib zipfile + ElementTree.

    Returns: [(sheet_name, [(row_num, [cell_str, ...]), ...]), ...]
    """
    with zipfile.ZipFile(long_path(path)) as z:
        return _read_xlsx_sheets_from_zip(z)


def _extract_xlsx_sheets(sheets: List[Tuple[str, List[Tuple[int, List[str]]]]]) -> Dict[str, Any]:
    chunks: List[Dict[str, Any]] = []
    entities: List[Dict[str, Any]] = []
    for sname, rows in sheets:
        for rnum, vals in rows:
            line = " | ".join(v.replace("\n", " ") for v in vals if v)
            if not line:
                continue
            loc = f"{sname}!R{rnum}"
            chunks.append(
                {
                    "kind": "xlsx_row",
                    "location": loc,
                    "page": None,
                    "row_num": rnum,
                    "bbox": None,
                    "text": line,
                }
            )
            for ekind, eval_ in extract_entities_from_text(line):
                entities.append(
                    {
                        "kind": ekind,
                        "value": eval_,
                        "location": loc,
                        "page": None,
                        "bbox": None,
                    }
                )
    return {"pages": len(sheets), "annots": 0, "ocr_status": "not_needed", "chunks": chunks, "entities": entities}


def extract_xlsx(path: str) -> Dict[str, Any]:
    """Extract all non-empty rows from .xlsx/.xlsm as searchable chunks + entities."""
    return _extract_xlsx_sheets(read_xlsx_sheets(path))


def extract_xlsx_bytes(data: bytes) -> Dict[str, Any]:
    """Extract .xlsx/.xlsm directly from in-memory bytes."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return _extract_xlsx_sheets(_read_xlsx_sheets_from_zip(z))


def _extract_docx_from_zip(z: zipfile.ZipFile) -> Dict[str, Any]:
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    chunks: List[Dict[str, Any]] = []
    entities: List[Dict[str, Any]] = []
    if "word/document.xml" not in z.namelist():
        return {"pages": 0, "annots": 0, "ocr_status": "not_needed", "chunks": [], "entities": []}
    root = ET.fromstring(z.read("word/document.xml"))
    p_idx = 0
    for p in root.findall(".//w:p", ns):
        txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
        if not txt:
            continue
        p_idx += 1
        loc = f"P{p_idx}"
        chunks.append(
            {
                "kind": "docx_para",
                "location": loc,
                "page": None,
                "row_num": p_idx,
                "bbox": None,
                "text": txt,
            }
        )
        for ekind, eval_ in extract_entities_from_text(txt):
            entities.append(
                {
                    "kind": ekind,
                    "value": eval_,
                    "location": loc,
                    "page": None,
                    "bbox": None,
                }
            )
    return {"pages": p_idx, "annots": 0, "ocr_status": "not_needed", "chunks": chunks, "entities": entities}


def extract_docx(path: str) -> Dict[str, Any]:
    """Extract paragraphs and table rows from .docx using stdlib zipfile + ElementTree."""
    with zipfile.ZipFile(long_path(path)) as z:
        return _extract_docx_from_zip(z)


def extract_docx_bytes(data: bytes) -> Dict[str, Any]:
    """Extract .docx directly from in-memory bytes."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return _extract_docx_from_zip(z)


def extract_bytes(data: bytes, ext: str, *, ocr_fallback: bool = True) -> Dict[str, Any]:
    """Dispatch in-memory extraction for supported non-DWG document types."""
    low = ext.lower()
    if low == ".pdf":
        return extract_pdf_bytes(data, ocr_fallback=ocr_fallback)
    if low in (".xlsx", ".xlsm"):
        return extract_xlsx_bytes(data)
    if low == ".docx":
        return extract_docx_bytes(data)
    return {"pages": 0, "annots": 0, "ocr_status": "not_needed", "chunks": [], "entities": []}


def extract_file_worker(args: Tuple[Any, ...]) -> Tuple[str, Dict[str, Any], str]:
    """Multiprocessing worker entry point: (sha256, abs_path, ext[, ocr_fallback]) -> (sha256, result, error)."""
    sha, abs_path, ext = args[0], args[1], args[2]
    ocr_fallback = bool(args[3]) if len(args) > 3 else True
    try:
        if ext == ".pdf":
            return sha, extract_pdf(abs_path, ocr_fallback=ocr_fallback), ""
        if ext in (".xlsx", ".xlsm"):
            return sha, extract_xlsx(abs_path), ""
        if ext == ".docx":
            return sha, extract_docx(abs_path), ""
        return sha, {"pages": 0, "annots": 0, "ocr_status": "not_needed", "chunks": [], "entities": []}, ""
    except Exception as e:
        return sha, {"pages": 0, "annots": 0, "ocr_status": "not_needed", "chunks": [], "entities": []}, str(e)
