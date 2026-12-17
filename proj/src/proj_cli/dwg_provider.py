"""External DWG provider delegating conversion/inspection to the installed `cad` CLI."""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

import pymupdf

from .extractors import extract_entities_from_text
from .paths import long_path, strip_long_path

MTEXT_FMT_RE = re.compile(r"\\[A-Za-z][^;]*;|[{}]|\\P")


def _clean_dxf_text(s: str) -> str:
    s = MTEXT_FMT_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_dxf_texts(dxf_path: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fast pure-Python ASCII DXF parser for TEXT, MTEXT, and ATTRIB entities with (x, y) coords."""
    chunks: List[Dict[str, Any]] = []
    entities: List[Dict[str, Any]] = []

    with open(long_path(dxf_path), "r", encoding="utf-8", errors="ignore") as f:
        lines = [line.rstrip("\r\n") for line in f]

    in_entities = False
    i = 0
    n = len(lines)
    cur_type = ""
    cur_layer = ""
    cur_text_parts: List[str] = []
    cur_tag = ""
    cur_x = 0.0
    cur_y = 0.0

    def flush() -> None:
        nonlocal cur_type, cur_layer, cur_text_parts, cur_tag, cur_x, cur_y
        if cur_type in ("TEXT", "MTEXT", "ATTRIB") and cur_text_parts:
            txt = _clean_dxf_text("".join(cur_text_parts))
            if txt:
                loc = f"{cur_type}:{cur_layer or '0'}"
                if cur_tag:
                    loc += f":{cur_tag}"
                bbox = f"{cur_x:.1f},{cur_y:.1f}"
                chunks.append(
                    {
                        "kind": "dwg_text",
                        "location": loc,
                        "page": None,
                        "row_num": None,
                        "bbox": bbox,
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
                            "bbox": bbox,
                        }
                    )
        cur_type = ""
        cur_layer = ""
        cur_text_parts = []
        cur_tag = ""
        cur_x = 0.0
        cur_y = 0.0

    while i + 1 < n:
        code = lines[i].strip()
        val = lines[i + 1]
        i += 2

        if code == "0" and val.strip() == "SECTION":
            continue
        if code == "2" and val.strip() == "ENTITIES":
            in_entities = True
            continue
        if code == "0" and val.strip() == "ENDSEC" and in_entities:
            flush()
            in_entities = False
            continue
        if not in_entities:
            continue

        if code == "0":
            flush()
            cur_type = val.strip().upper()
            continue

        if cur_type not in ("TEXT", "MTEXT", "ATTRIB"):
            continue

        if code == "8":
            cur_layer = val.strip()
        elif code in ("1", "3"):
            cur_text_parts.append(val)
        elif code == "2" and cur_type == "ATTRIB":
            cur_tag = val.strip()
        elif code == "10":
            try:
                cur_x = float(val.strip())
            except ValueError:
                pass
        elif code == "20":
            try:
                cur_y = float(val.strip())
            except ValueError:
                pass

    flush()
    return chunks, entities


def extract_dwg_via_cad(dwg_path: str, sha: str, cache_dir: str) -> Tuple[Dict[str, Any], str]:
    """Convert .dwg -> cached .dxf via `cad convert` (Ring 1B headless) and extract texts/attributes."""
    cad_bin = shutil.which("cad")
    if not cad_bin:
        return {"pages": 0, "annots": 0, "chunks": [], "entities": []}, "cad CLI not found in PATH"

    os.makedirs(long_path(cache_dir), exist_ok=True)
    dxf_out = os.path.join(cache_dir, f"{sha[:16]}.dxf")

    if not os.path.exists(long_path(dxf_out)):
        src_clean = strip_long_path(dwg_path)
        # Stage output inside cad's sanctioned workspace/scratch/proj_cli to respect cad-cli sandbox policy
        cad_ws = os.path.join(os.path.expanduser("~"), ".agents", "skills", "cad", "workspace", "scratch", "proj_cli")
        os.makedirs(cad_ws, exist_ok=True)
        staged_dxf = os.path.join(cad_ws, f"{sha[:16]}.dxf")
        tmp_dwg = None
        src_for_cad = src_clean
        if len(src_clean) > 240:
            tmp_dwg = os.path.join(cad_ws, f"{sha[:16]}.dwg")
            shutil.copy2(long_path(dwg_path), tmp_dwg)
            src_for_cad = tmp_dwg

        try:
            cmd = [cad_bin, "convert", "--file", src_for_cad, "--out", staged_dxf, "--format", "dxf", "--apply"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if proc.returncode != 0 or not os.path.exists(staged_dxf):
                err_msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
                return {"pages": 0, "annots": 0, "chunks": [], "entities": []}, f"cad convert failed: {err_msg}"
            shutil.move(staged_dxf, long_path(dxf_out))
        except Exception as e:
            return {"pages": 0, "annots": 0, "chunks": [], "entities": []}, f"cad convert error: {e}"
        finally:
            for p_tmp in (tmp_dwg, staged_dxf):
                if p_tmp and os.path.exists(p_tmp):
                    try:
                        os.remove(p_tmp)
                    except OSError:
                        pass

    chunks, entities = _parse_dxf_texts(dxf_out)
    return {"pages": 1, "annots": len(chunks), "chunks": chunks, "entities": entities}, ""


_ISO_PAPERS_MM: List[Tuple[str, float, float]] = [
    ("ISO full bleed A0 (1189.00 x 841.00 MM)", 1189.0, 841.0),
    ("ISO full bleed A1 (841.00 x 594.00 MM)", 841.0, 594.0),
    ("ISO full bleed A2 (594.00 x 420.00 MM)", 594.0, 420.0),
    ("ISO full bleed A3 (420.00 x 297.00 MM)", 420.0, 297.0),
    ("ISO full bleed A4 (297.00 x 210.00 MM)", 297.0, 210.0),
]


def _iso_paper_for_pdf_rect(width_pt: float, height_pt: float) -> Tuple[str, str]:
    """Map PDF page dimensions (in points) to closest AutoCAD ISO full-bleed paper name and orientation ('L'|'P')."""
    w_mm = abs(width_pt) * 25.4 / 72.0
    h_mm = abs(height_pt) * 25.4 / 72.0
    orient = "L" if w_mm >= h_mm else "P"
    long_mm = max(w_mm, h_mm)
    short_mm = min(w_mm, h_mm)
    best_name = _ISO_PAPERS_MM[1][0]  # default A1
    best_err = float("inf")
    for name, pw, ph in _ISO_PAPERS_MM:
        err = abs(long_mm - pw) + abs(short_mm - ph)
        if err < best_err:
            best_err = err
            best_name = name
    return best_name, orient


def find_accoreconsole() -> Optional[str]:
    """Locate AutoCAD headless accoreconsole.exe (newest installed version first)."""
    env_p = os.environ.get("PROJ_ACCORECONSOLE", "").strip()
    if env_p and os.path.exists(env_p):
        return env_p
    for cand in ("accoreconsole.exe", "accoreconsole"):
        found = shutil.which(cand)
        if found:
            return found
    prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    hits = sorted(
        glob.glob(os.path.join(prog_files, "Autodesk", "AutoCAD *", "accoreconsole.exe")),
        reverse=True,
    )
    return hits[0] if hits else None


def _lisp_escape(s: str) -> str:
    return s.replace("\\", "/").replace('"', '\\"')


def plot_dwg_shx_pdf(
    dwg_path: str,
    dwg_sha: str,
    cache_dir: str,
    target_pdf_path: Optional[str] = None,
    timeout: int = 120,
) -> Tuple[Optional[str], str]:
    """Plot all paper-space layouts of a .dwg to a cached multi-page PDF with PDFSHX=1 via accoreconsole.exe.

    Preserves each layout's saved AutoCAD PDF .pc3 page setup when present; falls back to 1:1 Layout plot on
    AutoCAD PDF (General Documentation).pc3 matched to the target PDF's ISO paper size when a layout uses a
    system printer (e.g. Microsoft Print to PDF).
    """
    os.makedirs(long_path(cache_dir), exist_ok=True)
    cached_pdf = os.path.join(cache_dir, f"{dwg_sha[:16]}.pdf")
    if os.path.exists(long_path(cached_pdf)) and os.path.getsize(long_path(cached_pdf)) > 0:
        return cached_pdf, ""

    accore = find_accoreconsole()
    if not accore:
        return None, "accoreconsole.exe not found"

    # Determine expected page specs (paper, orient) from target PDF if provided
    page_specs: List[Tuple[str, str]] = []
    if target_pdf_path and os.path.exists(long_path(target_pdf_path)):
        try:
            tdoc = pymupdf.open(long_path(target_pdf_path))
            try:
                for pg in tdoc:
                    page_specs.append(_iso_paper_for_pdf_rect(pg.rect.width, pg.rect.height))
            finally:
                tdoc.close()
        except Exception:
            page_specs = []
    default_paper, default_orient = page_specs[0] if page_specs else (_ISO_PAPERS_MM[1][0], "L")

    with tempfile.TemporaryDirectory(prefix="proj_shx_") as tmpdir:
        src_clean = strip_long_path(dwg_path)
        src_for_acad = src_clean
        if len(src_clean) > 240:
            tmp_dwg = os.path.join(tmpdir, f"{dwg_sha[:16]}.dwg")
            shutil.copy2(long_path(dwg_path), tmp_dwg)
            src_for_acad = tmp_dwg

        out_dir_lsp = _lisp_escape(tmpdir)
        specs_lsp_items = " ".join(
            f'("{_lisp_escape(p)}" . "{o}")' for p, o in page_specs
        )
        lsp_body = f"""(defun c:PLOTALLSHX ( / laydict lst cur_name ed tabord cfg sorted idx name outpdf specs spec paper orient)
  (setvar "CMDECHO" 0)
  (setvar "FILEDIA" 0)
  (setvar "BACKGROUNDPLOT" 0)
  (setvar "PDFSHX" 1)
  (setq specs '({specs_lsp_items}))
  (setq laydict (dictsearch (namedobjdict) "ACAD_LAYOUT"))
  (setq lst nil)
  (setq cur_name nil)
  (foreach pair laydict
    (cond
      ((= (car pair) 3) (setq cur_name (cdr pair)))
      ((and (= (car pair) 350) cur_name)
        (setq ed (entget (cdr pair)))
        (setq tabord (cdr (assoc 71 ed)))
        (setq cfg (cdr (assoc 2 ed)))
        (if (/= (strcase cur_name) "MODEL")
          (setq lst (cons (list (if tabord tabord 999) cur_name (if cfg cfg "")) lst))
        )
        (setq cur_name nil)
      )
    )
  )
  (setq sorted (vl-sort lst (function (lambda (a b) (< (car a) (car b))))))
  (setq idx 1)
  (foreach item sorted
    (setq name (cadr item))
    (setq cfg (caddr item))
    (setq outpdf (strcat "{out_dir_lsp}/page_" (itoa idx) ".pdf"))
    (setvar "CTAB" name)
    (if (and cfg (wcmatch (strcase cfg) "*PDF*.PC3"))
      (command "_-PLOT" "N" name "" cfg outpdf "N" "Y")
      (progn
        (setq spec (nth (1- idx) specs))
        (setq paper (if spec (car spec) "{_lisp_escape(default_paper)}"))
        (setq orient (if spec (cdr spec) "{default_orient}"))
        (command "_-PLOT" "Y" name "AutoCAD PDF (General Documentation).pc3" paper "M" orient "N" "L" "1:1" "0,0" "Y" "." "Y" "N" "N" "N" outpdf "N" "Y")
      )
    )
    (setq idx (1+ idx))
  )
  (princ)
)
"""
        lsp_path = os.path.join(tmpdir, "plot_all_shx.lsp")
        scr_path = os.path.join(tmpdir, "run.scr")
        with open(lsp_path, "w", encoding="ascii") as f:
            f.write(lsp_body)
        with open(scr_path, "w", encoding="ascii") as f:
            f.write(f'(load "{_lisp_escape(lsp_path)}")\nPLOTALLSHX\nQUIT\nY\n')

        try:
            proc = subprocess.run(
                [accore, "/i", src_for_acad, "/s", scr_path, "/l", "en-US"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except Exception as e:
            return None, f"accoreconsole plot error: {e}"

        page_pdfs = sorted(
            glob.glob(os.path.join(tmpdir, "page_*.pdf")),
            key=lambda p: int(re.search(r"page_(\d+)\.pdf$", p).group(1)),  # type: ignore[union-attr]
        )
        if not page_pdfs:
            err_tail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-300:]
            return None, f"accoreconsole produced 0 PDF pages: {err_tail}"

        merged = pymupdf.open()
        try:
            for pp in page_pdfs:
                sub = pymupdf.open(pp)
                try:
                    merged.insert_pdf(sub)
                finally:
                    sub.close()
            tmp_merged = os.path.join(tmpdir, "merged.pdf")
            merged.save(tmp_merged)
        finally:
            merged.close()

        shutil.copy2(tmp_merged, long_path(cached_pdf))
    return cached_pdf, ""
