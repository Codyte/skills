"""AI-first CLI catalog (`help --json`) and runnable verb schemas (`help <verb> --schema`)."""

from __future__ import annotations

from typing import Any, Dict, List

from . import __version__
from .profiles import BUILTIN_PROFILE_NAMES

_VERB_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "index": {
        "verb": "index",
        "usage": "proj index <dir> [--profile NAME|PATH] [--with-dwg] [--no-ocr] [--workers N] [--force] [--db PATH] [--out PATH]",
        "summary": "Index or incrementally update a project folder (incl. .zip transmittals & OCR fallback).",
        "example": {"cmd": ["index", "./project", "--profile", "auto", "--workers", "8"]},
        "flags": {
            "dir": "Project root directory (required positional).",
            "--db": "Custom SQLite DB path.",
            "--profile": "Profile: auto, generic, isa-5.1, iec-61355, or JSON path.",
            "--with-dwg": "Also index .dwg files via installed `cad` CLI.",
            "--no-ocr": "Disable OCR fallback for scanned PDFs.",
            "--workers": "Parallel worker count (default: 8).",
            "--force": "Rebuild index from scratch.",
            "--out": "Write full JSON output to file.",
        },
        "outputKeys": ["projectDir", "dbPath", "profile", "totalFiles", "uniqueHashes", "zipEntriesIndexed", "zipSecuritySkipped", "ocrApplied", "ocrSkippedNoEngine", "totalChunks", "totalEntities", "latestFiles", "errorsCount"],
    },
    "docs": {
        "verb": "docs",
        "usage": "proj docs [--dir DIR] [--db PATH] [--latest] [--code PAT] [--type EXT] [--dups] [--limit N] [--out PATH]",
        "summary": "List indexed documents, revisions, virtual .zip entries, and exact duplicates.",
        "example": {"cmd": ["docs", "--dir", "./project", "--latest", "--type", "pdf"]},
        "flags": {
            "--dir": "Project root directory (default: cwd).",
            "--db": "Custom SQLite DB path.",
            "--latest": "Show only latest non-old revision per doc.",
            "--code": "Filter by doc code or path substring.",
            "--type": "Extension filter: pdf, xlsx, dwg, docx.",
            "--dups": "Include exact sha256 duplicate groups.",
            "--limit": "Max rows (default: 50).",
            "--out": "Write full JSON output to file.",
        },
        "outputKeys": ["totalMatched", "shown", "files", "duplicateGroups"],
    },
    "search": {
        "verb": "search",
        "usage": "proj search <query> [--dir DIR] [--db PATH] [--latest|--all-revs] [--type EXT] [--scope SUB] [--limit N] [--out PATH]",
        "summary": "Full-text search (FTS5) across PDF text, SHX annots, OCR, XLSX, DOCX, DWG, and ZIPs.",
        "example": {"cmd": ["search", "PIT-101", "--dir", "./project", "--latest"]},
        "flags": {
            "query": "Search term or phrase (required positional).",
            "--dir": "Project root directory.",
            "--db": "Custom SQLite DB path.",
            "--latest": "Search latest revisions only (default).",
            "--all-revs": "Include obsolete/older revisions.",
            "--type": "Extension filter: pdf, xlsx, dwg, docx.",
            "--scope": "Relative path substring filter.",
            "--limit": "Max hits (default: 30).",
            "--out": "Write full JSON output to file.",
        },
        "outputKeys": ["query", "latestOnly", "shown", "hits"],
    },
    "tag": {
        "verb": "tag",
        "usage": "proj tag <TAG> [--dir DIR] [--db PATH] [--latest|--all-revs] [--limit N] [--out PATH]",
        "summary": "Cross-document X-ray for an instrument, cable, junction box, or area tag.",
        "example": {"cmd": ["tag", "PIT-101", "--dir", "./project"]},
        "flags": {
            "tag": "Tag to trace (required positional).",
            "--dir": "Project root directory.",
            "--db": "Custom SQLite DB path.",
            "--latest": "Latest revisions only (default).",
            "--all-revs": "Include obsolete/older revisions.",
            "--limit": "Max entity/context hits (default: 50).",
            "--out": "Write full JSON output to file.",
        },
        "outputKeys": ["tag", "latestOnly", "filesMatched", "entityHits", "documents"],
    },
    "area": {
        "verb": "area",
        "usage": "proj area <target> [--dir DIR] [--db PATH] [--latest|--all-revs] [--limit N] [--out PATH]",
        "summary": "Trace an area or drawing: contained tags, cross-doc links, and missing doc refs.",
        "example": {"cmd": ["area", "8003", "--dir", "./project", "--limit", "80"]},
        "flags": {
            "target": "Area code, doc code, or path substring (required positional).",
            "--dir": "Project root directory (default: cwd).",
            "--db": "Custom SQLite DB path.",
            "--latest": "Latest revisions only (default).",
            "--all-revs": "Include older/obsolete revisions.",
            "--limit": "Max unique tags to cross-trace (default: 80).",
            "--out": "Write full JSON output to file.",
        },
        "outputKeys": ["target", "matchedBy", "matchedFiles", "summary", "missingDocRefs", "docRefs", "tags"],
    },
    "bom": {
        "verb": "bom",
        "usage": "proj bom <parse|audit> ...",
        "summary": "Parse or cross-audit a material catalog / BOM against indexed project files.",
        "subcommands": ["bom parse", "bom audit"],
        "example": {"cmd": ["bom", "parse", "./catalog.xlsx"]},
        "flags": {"subcommand": "Use `help bom parse --schema` or `help bom audit --schema`."},
        "outputKeys": ["subcommands"],
    },
    "bom parse": {
        "verb": "bom parse",
        "usage": "proj bom parse <file> [--filter TEXT] [--out PATH]",
        "summary": "Parse BOM / material catalog (.xlsm/.xlsx/.pdf) into structured JSON.",
        "example": {"cmd": ["bom", "parse", "./catalog.xlsx", "--filter", "cabo"]},
        "flags": {
            "file": "Path to BOM / catalog file (required positional).",
            "--filter": "Filter items by code/description/discipline substring.",
            "--out": "Write full JSON output to file.",
        },
        "outputKeys": ["source", "sourceType", "totalItems", "uniqueCodes", "duplicateCodesInMemorial", "items"],
    },
    "bom audit": {
        "verb": "bom audit",
        "usage": "proj bom audit <memorial> [--dir DIR] [--db PATH] [--scope SUB] [--all-revs] [--out PATH]",
        "summary": "Cross-audit catalog material codes against indexed project lists & drawings.",
        "example": {"cmd": ["bom", "audit", "./catalog.xlsx", "--dir", "./project"]},
        "flags": {
            "memorial": "Path to BOM / catalog file (required positional).",
            "--dir": "Project root directory.",
            "--db": "Custom SQLite DB path.",
            "--scope": "Relative path substring filter.",
            "--all-revs": "Include older/obsolete revisions.",
            "--out": "Write full JSON output to file.",
        },
        "outputKeys": ["memorial", "scope", "summary", "missingFromMemorial", "matchedInLCs", "catalogItems"],
    },
    "crop": {
        "verb": "crop",
        "usage": "proj crop <pdf> [--page N] [--match TEXT | --bbox x0,y0,x1,y1] [--pad PT] [--dpi N] [--out PNG]",
        "summary": "Render a tight PNG evidence crop around a text/SHX match or bbox on a PDF.",
        "example": {"cmd": ["crop", "./drawing.pdf", "--page", "1", "--match", "PIT-101"]},
        "flags": {
            "pdf": "Path to PDF file (required positional).",
            "--page": "1-based page number (default: 1).",
            "--match": "Text or SHX annotation to locate.",
            "--bbox": "Explicit x0,y0,x1,y1 coordinates.",
            "--pad": "Padding in PDF points (default: 120).",
            "--dpi": "Output DPI (default: 200).",
            "--out": "Output PNG path.",
        },
        "outputKeys": ["pdf", "page", "match", "clip", "width", "height", "out"],
    },
    "report": {
        "verb": "report",
        "usage": "proj report [dir] [--scope SUB] [--memorial PATH] [--profile NAME|PATH] [--format LIST] [--out-dir DIR] [--all-revs] [--with-crops] [--max-crops N] [--db PATH]",
        "summary": "Generate multi-format audit report (md, csv, html, json) via canonical IR.",
        "example": {"cmd": ["report", "./project", "--profile", "auto", "--format", "md,csv,html,json"]},
        "flags": {
            "dir": "Project root directory (default: cwd).",
            "--scope": "Relative path substring filter.",
            "--memorial": "Explicit path to material catalog (.xlsm/.xlsx/.pdf).",
            "--profile": "Profile: auto, generic, isa-5.1, iec-61355, or JSON path.",
            "--format": "Comma-separated formats (default: md,csv,html,json).",
            "--out-dir": "Output directory.",
            "--all-revs": "Include older/obsolete revisions.",
            "--with-crops": "Render PNG evidence crops.",
            "--max-crops": "Max PNG crops (default: 120).",
            "--db": "Custom SQLite DB path.",
        },
        "outputKeys": ["outDir", "profile", "files", "summary"],
    },
    "open": {
        "verb": "open",
        "usage": "proj open <path> [--port N] [--no-browser]",
        "summary": "Serve report.html locally (127.0.0.1) so links open files natively via OS.",
        "example": {"cmd": ["open", "./.proj-reports/all/report.html", "--no-browser"]},
        "flags": {
            "path": "Path to report.html or report directory (required positional).",
            "--port": "Local HTTP port (default: ephemeral).",
            "--no-browser": "Do not auto-open browser.",
        },
        "outputKeys": ["url", "reportDir", "projectDir"],
    },
    "diff-rev": {
        "verb": "diff-rev",
        "usage": "proj diff-rev <base> <target> [--dir DIR] [--db PATH] [--scope SUB] [--all-revs] [--only LIST] [--limit N] [--out PATH]",
        "summary": "Compare two indexed revisions (SQLite DBs, dirs, JSON snapshots, or emissions).",
        "example": {"cmd": ["diff-rev", "./rev0.sqlite", "./rev1.sqlite", "--only", "drawings,tags,bom"]},
        "flags": {
            "base": "Base revision (.sqlite, dir, .json, or filter).",
            "target": "Target revision (.sqlite, dir, .json, or filter).",
            "--dir": "Project root directory (in-DB comparison).",
            "--db": "Custom SQLite DB path.",
            "--scope": "Relative path substring filter.",
            "--all-revs": "Include obsolete/non-latest files.",
            "--only": "Comma-separated sections: drawings,tags,bom.",
            "--limit": "Max items per list (0 = auto-cap).",
            "--out": "Write full JSON diff to file.",
        },
        "outputKeys": ["base", "target", "summary", "drawings", "tags", "bom"],
    },
    "io-audit": {
        "verb": "io-audit",
        "usage": "proj io-audit --manifest <file> [--dir DIR] [--db PATH] [--scope SUB] [--all-revs] [--strict] [--out PATH]",
        "summary": "Cross-check indexed PDF/Excel/DWG tags & addresses against io-manifest/v1.",
        "example": {"cmd": ["io-audit", "--manifest", "./manifest.json", "--dir", "./project", "--strict"]},
        "flags": {
            "--manifest": "Path to io-manifest/v1 JSON file (required).",
            "--dir": "Project root directory (default: cwd).",
            "--db": "Custom SQLite DB path.",
            "--scope": "Relative path substring filter.",
            "--all-revs": "Include older/obsolete revisions.",
            "--strict": "Exit non-zero when any issue exists.",
            "--out": "Write full JSON audit report to file.",
        },
        "outputKeys": ["schema", "manifest", "passed", "strict", "summary", "issues"],
    },
    "help": {
        "verb": "help",
        "usage": "proj help [verb...] [--json | --schema]",
        "summary": "Show compact JSON verb catalog or per-verb runnable JSON schema.",
        "example": {"cmd": ["help", "--json"]},
        "flags": {
            "verb": "Optional verb name (e.g. io-audit, bom audit).",
            "--json": "Emit compact JSON verb catalog (<= 9.5 KB).",
            "--schema": "Emit runnable JSON skeleton (< 2 KB) for verb.",
        },
        "outputKeys": ["name", "version", "profiles", "verbs"],
    },
}


def list_all_verbs() -> List[str]:
    return sorted(_VERB_SCHEMAS.keys())


def build_help_catalog() -> Dict[str, Any]:
    """Build a compact JSON catalog guaranteed well under 9.5 KB."""
    verbs_out: List[Dict[str, str]] = []
    for name in sorted(_VERB_SCHEMAS.keys()):
        entry = _VERB_SCHEMAS[name]
        verbs_out.append(
            {
                "verb": name,
                "summary": entry["summary"],
                "usage": entry["usage"],
            }
        )
    return {
        "name": "proj-cli",
        "command": "proj",
        "version": __version__,
        "profiles": list(BUILTIN_PROFILE_NAMES),
        "outputLimitBytes": 9500,
        "verbs": verbs_out,
    }


def get_verb_schema(verb: str) -> Dict[str, Any]:
    """Return the runnable JSON schema skeleton for a verb (raises KeyError if unknown)."""
    key = " ".join((verb or "").strip().lower().split())
    if key in _VERB_SCHEMAS:
        return dict(_VERB_SCHEMAS[key])
    # Allow underscore/hyphen flexibility for convenience
    alt = key.replace("_", "-")
    if alt in _VERB_SCHEMAS:
        return dict(_VERB_SCHEMAS[alt])
    raise KeyError(f"Unknown verb '{verb}'. Available: {', '.join(list_all_verbs())}")
