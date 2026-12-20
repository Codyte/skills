---
name: proj
description: Index, search, trace tags, crop drawings, and audit engineering BOMs across PDFs (including AutoCAD SHX annotations), Excel (.xlsx/.xlsm), DOCX, and DWG (via `cad` CLI) using local SQLite + FTS5 with strict JSON output.
---

# `proj` — Engineering Project Indexer & Cross-Document Auditor

Zero-fluff, offline-first CLI (`proj`) for large multi-discipline engineering projects (PDFs, Excel `.xlsx/.xlsm`, DOCX, and DWG via `cad` CLI).

## Key Capabilities
- **Windows long-path safe (`\\?\`):** zero failures on `>260`-char OneDrive/SharePoint paths.
- **Exact content deduplication (`sha256`):** indexes each unique file once even across multiple mirrors/revisions.
- **AutoCAD SHX PDF annotations:** extracts `pdf_annot` text + exact `bbox` coordinates from CAD-plotted PDFs where `get_text()` only sees the title block.
- **Revision awareness:** automatically parses `&CR-...` doc codes, revisions, `EMISSAO-A`/`EMISSAO-B`, and `_old` folders to mark `is_latest=1`.
- **DWG via `cad` CLI:** converts `.dwg` -> cached `.dxf` (`cad convert`, Ring 1B headless) and indexes `TEXT`/`MTEXT`/`ATTRIB` with `(x, y)` coordinates.
- **Hook-up / Tubing & Mechanical Audit:** auto-discovers instrumentation hook-up typicals (`&CR-J-ZH 8001/8002`) and Swagelok/tubing quote PDFs, reconciles BOM quantities vs project drawings & `LP 1003`, and renders gridline-snapped interactive 2D hotspots in `report.html` (`Tubing & Mecânica` tab + `03 · Típicos & Cotação` 2D folder).

## Commands
- `proj index <dir> [--with-dwg] [--workers 8] [--force]`
- `proj docs [--dir DIR] [--latest] [--code PAT] [--type pdf|xlsx|dwg|docx] [--dups]`
- `proj search <query> [--dir DIR] [--latest|--all-revs] [--type ...] [--scope SUBSTR]`
- `proj tag <TAG> [--dir DIR] [--latest|--all-revs]`
- `proj area <target> [--dir DIR] [--db PATH] [--latest|--all-revs] [--limit N] [--out PATH]` — trace an area or drawing: extracts contained tags + cross-document links and flags missing `&CR-...` referenced documents.
- `proj bom parse <memorial.xlsm|pdf> [--filter TEXT] [--out PATH]`
- `proj bom audit <memorial.xlsm|pdf> [--dir DIR] [--scope SUBSTR] [--out PATH]`
- `proj diff-rev <base> <target> [--dir DIR] [--db PATH] [--scope SUBSTR] [--all-revs] [--only drawings,tags,bom] [--limit N] [--out PATH]` — compare two indexed revisions (two SQLite project DBs, indexed project dirs, JSON snapshots / `report_model.json`, or two in-DB emissions) and emit deterministic JSON (`added`, `removed`, `changed` drawings, tags, and BOM items; inline output strictly capped `<= 9.5 KB` with spill/full `--out` support).
- `proj io-audit --manifest <io-manifest.json> [--dir DIR] [--db PATH] [--scope SUBSTR] [--all-revs] [--strict] [--out FILE]` — cross-check indexed PDF/Excel/DWG instrument tags, addresses, and directions against `io-manifest/v1` and emit deterministic issue codes (`ADDRESS_MISMATCH`, `DIRECTION_MISMATCH`, `MISSING_IN_DOCS`, `MISSING_IN_PLC`) sorted by `(code, tag)`. Inline JSON capped `<= 9.5 KB` with spill/full `--out`; exits non-zero under `--strict` when defects exist.
- `proj report <dir> [--scope SUBSTR] [--memorial PATH] [--profile auto|generic|linde|PATH] [--format md,csv,html,json] [--out-dir DIR] [--all-revs] [--with-crops] [--max-crops N] [--db PATH]` — generate canonical IR + `report.md`, `trace_matrix.csv`, `bom_audit.csv`, `findings.csv`, offline 3-pane `report.html` (+ optional PNG crops), and `report_model.json`.
- `proj open <report.html|dir> [--port 0] [--no-browser]` — serve `report.html` on `127.0.0.1` so clicking `Abrir` launches `.xlsx`/`.dwg`/`.pdf` natively without browser downloads.
- `proj crop <pdf> --page N (--match TEXT | --bbox x0,y0,x1,y1) [--pad 120] [--dpi 200] [--out PATH]`
