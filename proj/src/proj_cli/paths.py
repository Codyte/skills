"""Path helpers (Windows long-path safe), filename metadata parsing, and output guard."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Optional

DOC_CODE_RE = re.compile(r"(&CR-[A-Z]-[A-Z]{2}\s*\d+(?:\.\d+)?)", re.IGNORECASE)
REV_RE = re.compile(r"(?:\((?:PT|EN|ES)\))?[_\s-]*(?:Rev\.?\s*)?(\d+(?:\.\d+)?)(?=\s*(?:-|\.|_|$))", re.IGNORECASE)
EMISSAO_RE = re.compile(r"(EMISSAO-[A-Z]|Revisao[_\s-]?\d+)", re.IGNORECASE)

SUPPORTED_EXTS = {".pdf", ".xlsx", ".xlsm", ".docx", ".dwg"}


def long_path(p: str | os.PathLike[str]) -> str:
    """Return Windows extended-length path (\\\\?\\) when needed to bypass MAX_PATH (260)."""
    s = os.path.abspath(os.fspath(p))
    if os.name == "nt":
        if s.startswith("\\\\?\\"):
            return s
        if s.startswith("\\\\"):
            return "\\\\?\\UNC\\" + s[2:]
        return "\\\\?\\" + s
    return s


def strip_long_path(p: str) -> str:
    """Strip Windows \\\\?\\ prefix for display/JSON output."""
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def sha256_file(path: str, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(long_path(path), "rb") as f:
        while True:
            b = f.read(chunk_size)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def parse_doc_metadata(rel_path: str) -> Dict[str, Any]:
    """Extract Linde/engineering doc code, revision, emission, and obsolete flag from path."""
    norm = rel_path.replace("/", "\\")
    parts_lower = [p.lower() for p in norm.split("\\")]
    fname = os.path.basename(norm)
    stem = os.path.splitext(fname)[0]

    is_old = any(
        p in ("_old", "old", "obsoletos", "cotacoes_obsoletos", "listas_obsoletos")
        or p.startswith("_old")
        or "obsoleto" in p
        for p in parts_lower
    )

    doc_code: Optional[str] = None
    m_code = DOC_CODE_RE.search(fname)
    if m_code:
        doc_code = re.sub(r"\s+", " ", m_code.group(1).upper())

    rev: Optional[str] = None
    rev_num: float = -1.0
    if m_code:
        tail = stem[m_code.end():]
        m_rev = REV_RE.search(tail)
        if m_rev:
            rev = m_rev.group(1)
            try:
                rev_num = float(rev)
            except ValueError:
                rev_num = -1.0
    else:
        m_rev2 = re.search(r"Rev\.?\s*(\d+(?:\.\d+)?)", stem, re.IGNORECASE)
        if m_rev2:
            rev = m_rev2.group(1)
            try:
                rev_num = float(rev)
            except ValueError:
                rev_num = -1.0

    emissao: Optional[str] = None
    m_em = EMISSAO_RE.search(norm)
    if m_em:
        emissao = m_em.group(1).upper()

    emissao_rank = 0
    if emissao:
        if "EMISSAO-B" in emissao:
            emissao_rank = 20
        elif "EMISSAO-A" in emissao:
            emissao_rank = 10
        elif "REVISAO" in emissao:
            m_rn = re.search(r"(\d+)", emissao)
            emissao_rank = 15 + (int(m_rn.group(1)) if m_rn else 0)

    # Prefer official Recebidos_OneDrive / Revisao_2 over personal mirrors when tied
    source_rank = 2
    low = norm.lower()
    if "recebidos_onedrive" in low:
        source_rank = 3
    elif "onedrive_1_" in low or "automacao_jgabriel" in low:
        source_rank = 1

    return {
        "doc_code": doc_code,
        "rev": rev,
        "rev_num": rev_num,
        "emissao": emissao,
        "emissao_rank": emissao_rank,
        "source_rank": source_rank,
        "is_old": 1 if is_old else 0,
    }


def default_db_path(project_dir: str) -> str:
    return os.path.join(os.path.abspath(project_dir), ".proj-index.sqlite")


def output_limit_bytes() -> int:
    for env_var in ("PROJ_OUTPUT_LIMIT", "START_CLI_OUTPUT_LIMIT", "OC_BUDGET"):
        val = os.environ.get(env_var)
        if val and val.isdigit():
            return int(val)
    if any(k.startswith("ANTIGRAVITY_") for k in os.environ):
        return 9000
    return 24000


def emit_json(
    verb: str,
    data: Any,
    *,
    ok: bool = True,
    error: Optional[str] = None,
    out_path: Optional[str] = None,
    project_dir: Optional[str] = None,
) -> int:
    """Emit deterministic JSON respecting /onecall byte budget; spill full payload if oversized."""
    payload: Dict[str, Any] = {"ok": ok, "verb": verb, "data": data}
    if error:
        payload["error"] = error

    raw = json.dumps(payload, ensure_ascii=False, indent=None, separators=(",", ":"))
    if out_path:
        lp = long_path(out_path)
        os.makedirs(os.path.dirname(lp), exist_ok=True)
        with open(lp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        summary = {"ok": ok, "verb": verb, "writtenTo": strip_long_path(os.path.abspath(out_path)), "bytes": len(raw.encode("utf-8"))}
        sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
        return 0 if ok else 1

    limit = output_limit_bytes()
    raw_bytes = raw.encode("utf-8")
    if len(raw_bytes) <= limit:
        sys.stdout.write(raw + "\n")
        return 0 if ok else 1

    # Spill full JSON to scratch file inside project or temp
    spill_dir = os.path.join(os.path.abspath(project_dir), ".proj-cache", "spill") if project_dir else os.path.join(os.getcwd(), ".proj-cache", "spill")
    os.makedirs(long_path(spill_dir), exist_ok=True)
    spill_file = os.path.join(spill_dir, f"{verb.replace(' ', '_')}_{os.getpid()}.json")
    with open(long_path(spill_file), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    preview_budget = max(1500, limit - 400)
    preview = raw_bytes[:preview_budget].decode("utf-8", errors="ignore")
    envelope = {
        "ok": ok,
        "verb": verb,
        "truncated": True,
        "totalBytes": len(raw_bytes),
        "limitBytes": limit,
        "spillPath": strip_long_path(spill_file),
        "preview": preview + "...",
    }
    sys.stdout.write(json.dumps(envelope, ensure_ascii=False) + "\n")
    return 0 if ok else 1
