"""Declarative JSON project profiles, auto-detection, and document role classification."""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..paths import long_path

# Priority order matters: e.g. "memorial descritivo" (spec) before generic "memorial" (catalog).
ROLE_ORDER: List[str] = [
    "spec",
    "catalog",
    "cable_list",
    "layout",
    "typical",
    "pid",
    "datasheet",
    "quotation",
]

BUILTIN_PROFILE_NAMES: Tuple[str, ...] = ("generic", "isa-5.1", "iec-61355")

_PROFILES_DIR = Path(__file__).resolve().parent

_IEC_61355_DETECT_RE = re.compile(
    r"^(?:&[A-Z0-9]{2,4}-[A-Z]-[A-Z]{2}\s*\d|=[A-Z0-9]+\+[A-Z0-9]+&[A-Z]{2})",
    re.IGNORECASE,
)

_ISA_51_TAG_DETECT_RE = re.compile(
    r"^(?:PIT|PT|TIT|TT|FIT|FT|LIT|LT|AIT|AT|PDIT|PDT|PSV|PRV|SDV|BDV|XV|FV|PV|TV|LV|ZSC|ZSO|PSH|PSL|TSH|TSL)[-_]?\d{2,5}[A-Z]?$",
    re.IGNORECASE,
)


def _merge_profile(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for scalar in ("name", "description", "docCodeRegex"):
        if override.get(scalar):
            merged[scalar] = str(override[scalar])
    for list_key in ("obsoleteFolders", "clientSuppliedMarkers"):
        if isinstance(override.get(list_key), list):
            existing = list(merged.get(list_key) or [])
            merged[list_key] = list(dict.fromkeys([str(x) for x in override[list_key]] + existing))
    for key in ("docCodePatterns", "roleKeywords", "roleRegexes"):
        if isinstance(override.get(key), dict):
            section = merged.setdefault(key, {})
            for role, pats in override[key].items():
                if isinstance(pats, list):
                    existing = section.get(role, [])
                    section[role] = list(dict.fromkeys(pats + existing))
    return merged


def _load_builtin_profiles() -> Dict[str, Dict[str, Any]]:
    loaded: Dict[str, Dict[str, Any]] = {}
    generic_path = _PROFILES_DIR / "generic.json"
    with open(generic_path, "r", encoding="utf-8") as fh:
        generic_data = json.load(fh)
    loaded["generic"] = generic_data

    for name in BUILTIN_PROFILE_NAMES:
        if name == "generic":
            continue
        p = _PROFILES_DIR / f"{name}.json"
        with open(p, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        base_name = str(raw.get("extends", "generic")).lower()
        base = loaded.get(base_name, generic_data)
        loaded[name] = _merge_profile(base, raw)
    return loaded


BUILTIN_PROFILES: Dict[str, Dict[str, Any]] = _load_builtin_profiles()
GENERIC_PROFILE: Dict[str, Any] = BUILTIN_PROFILES["generic"]
ISA_51_PROFILE: Dict[str, Any] = BUILTIN_PROFILES["isa-5.1"]
IEC_61355_PROFILE: Dict[str, Dict[str, Any]] = BUILTIN_PROFILES["iec-61355"]


def list_profiles() -> List[Dict[str, str]]:
    """Return compact metadata for built-in declarative profiles."""
    return [
        {
            "name": name,
            "description": str(BUILTIN_PROFILES[name].get("description", "")),
        }
        for name in BUILTIN_PROFILE_NAMES
    ]


def detect_profile(conn: sqlite3.Connection) -> str:
    """Auto-detect 'iec-61355', 'isa-5.1', or 'generic' from indexed DB contents."""
    rows = conn.execute(
        "SELECT doc_code FROM files WHERE doc_code IS NOT NULL"
    ).fetchall()
    iec_hits = sum(1 for r in rows if _IEC_61355_DETECT_RE.match(str(r[0] or "").strip()))
    if iec_hits >= 3:
        return "iec-61355"

    tag_rows = conn.execute(
        "SELECT DISTINCT value FROM entities WHERE kind = 'inst_tag' LIMIT 200"
    ).fetchall()
    isa_hits = sum(1 for r in tag_rows if _ISA_51_TAG_DETECT_RE.match(str(r[0] or "").strip()))
    if isa_hits >= 5:
        return "isa-5.1"

    return "generic"


def load_profile(profile_name: str = "auto", conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Load 'auto', 'generic', 'isa-5.1', 'iec-61355', or a custom JSON profile file."""
    name = (profile_name or "auto").strip()
    low = name.lower()
    if low == "auto":
        detected = detect_profile(conn) if conn is not None else "generic"
        return copy.deepcopy(BUILTIN_PROFILES[detected])
    if low in BUILTIN_PROFILES:
        return copy.deepcopy(BUILTIN_PROFILES[low])

    lp = long_path(name)
    if os.path.isfile(lp):
        with open(lp, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError(f"Profile JSON must be an object: {name}")
        base_name = str(raw.get("extends", "generic")).lower()
        base = BUILTIN_PROFILES.get(base_name, GENERIC_PROFILE)
        if "name" not in raw:
            raw["name"] = os.path.splitext(os.path.basename(name))[0]
        return _merge_profile(base, raw)

    allowed = ", ".join(("auto",) + BUILTIN_PROFILE_NAMES)
    raise ValueError(f"Unknown profile '{profile_name}' (expected {allowed}, or JSON path).")


def classify_doc_role(
    rel_path: str,
    doc_code: Optional[str],
    ext: str,
    profile: Dict[str, Any] | str,
) -> str:
    """Classify a document into one of the canonical engineering roles."""
    prof = load_profile(profile) if isinstance(profile, str) else profile
    code_text = (doc_code or "").strip()
    path_text = (rel_path or "").strip()
    combined = f"{code_text} {path_text}".strip()
    combined_low = combined.lower()

    # 1. Explicit doc_code / engineering code regexes (highest precision)
    doc_patterns = prof.get("docCodePatterns") or {}
    for role in ROLE_ORDER:
        for pat in doc_patterns.get(role, []):
            if re.search(pat, combined, re.IGNORECASE):
                return role

    # 2. Keyword & word-boundary regex matching on doc_code + rel_path
    kw_map = prof.get("roleKeywords") or {}
    rx_map = prof.get("roleRegexes") or {}
    for role in ROLE_ORDER:
        for kw in kw_map.get(role, []):
            if kw.lower() in combined_low:
                return role
        for pat in rx_map.get(role, []):
            if re.search(pat, combined, re.IGNORECASE):
                return role

    return "other"


def normalize_tag_key(tag: str) -> str:
    """Normalize a tag for deduplication across hyphen/underscore/space variants (e.g. ES-8307 == ES8307)."""
    return re.sub(r"[-_\s]+", "", (tag or "").strip()).upper()


_TAG_MEANINGS: List[Tuple[Tuple[str, ...], str]] = [
    (("FIT",), "Transmissor Indicador de Vazão"),
    (("FT", "FE", "FI"), "Vazão (Elemento / Transmissor)"),
    (("PIT", "PT"), "Transmissor de Pressão"),
    (("PI", "PE"), "Pressão (Indicador / Elemento)"),
    (("PDIT", "PDT", "PDI"), "Pressão Diferencial"),
    (("TIT", "TT", "TE", "TI"), "Elemento / Transmissor de Temperatura"),
    (("LIT", "LT", "LE", "LI", "LSH", "LSL", "LSHH", "LSLL"), "Nível"),
    (("AIT", "AT", "AE", "AI"), "Analisador"),
    (("PSV", "PRV", "SDV", "BDV", "PV", "FV", "TV", "LV", "XV", "HV", "SV"), "Válvula"),
    (("HS",), "Chave Manual"),
    (("JBE", "JB"), "Caixa de Junção"),
    (("SK",), "Skid"),
    (("PNL", "MCC"), "Painel / CCM"),
    (("EL", "ES", "ET"), "Eletrocentro / Subestação / Trafo"),
    (("ZSC", "ZSO", "ZT", "ZS"), "Posição de Válvula"),
    (("PY", "QY", "KY", "XY", "FY", "LY", "TY"), "Solenoide / Relé"),
    (("XSHH", "XST", "ST", "VT", "VE"), "Velocidade / Vibração / Segurança"),
    (("PSH", "PSL", "PSHH", "TSH", "TSL", "FSH", "FSL"), "Chave de Processo (Alarme / Trip)"),
    (("MCBP", "MCSP", "CSUV", "CFO", "MCS", "MCE", "CBP", "CSP", "CTT", "CS", "CE", "CP"), "Cabo / Multicabo / Fibra"),
]


def decode_tag_meaning(tag: str) -> str:
    """Return a concise PT-BR ISA-5.1 / electrical engineering meaning for a tag."""
    norm = normalize_tag_key(tag)
    m = re.match(r"^([A-Z]+)", norm)
    if not m:
        return "Instrumento / Equipamento"
    prefix = m.group(1)
    for prefixes, label in _TAG_MEANINGS:
        if prefix in prefixes:
            return label
    return "Instrumento / Equipamento"


def extract_doc_title(rel_path: str, doc_code: Optional[str] = None) -> str:
    """Extract a human-readable document title from filename (after ' - ' or cleaned stem)."""
    fname = os.path.basename((rel_path or "").replace("\\", "/"))
    stem = os.path.splitext(fname)[0].strip()
    if not stem:
        return doc_code or ""

    if " - " in stem:
        after = stem.split(" - ", 1)[1].strip()
        cleaned = re.sub(r"[_\s]+(?:Rev\.?\s*\d+(?:\.\d+)?)$", "", after, flags=re.IGNORECASE).strip(" -_")
        if cleaned and not re.match(r"^(?:Rev\.?\s*\d+|EMISSAO-[A-Z])$", cleaned, re.IGNORECASE):
            return re.sub(r"\s+", " ", cleaned)

    cleaned = stem
    if doc_code:
        code_pat = re.escape(doc_code.strip()).replace(r"\ ", r"\s*")
        cleaned = re.sub(code_pat, "", cleaned, flags=re.IGNORECASE)
    else:
        cleaned = re.sub(r"&[A-Z0-9]{2,4}-[A-Z]-[A-Z]{2}\s*\d+(?:\.\d+)?", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\((?:PT|EN|ES)\)", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[_\s-]*(?:Rev\.?\s*)?\d+(?:\.\d+)?$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[_]+", " ", cleaned).strip(" -_")
    return re.sub(r"\s+", " ", cleaned) if cleaned else (doc_code or stem)
