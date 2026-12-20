---
name: proj
description: Index, search, trace tags, crop drawings, and audit engineering BOMs across PDFs (including AutoCAD SHX annotations and OCR fallback), Excel (.xlsx/.xlsm), DOCX, DWG (via `cad` CLI), and `.zip` transmittals using local SQLite + FTS5 with strict `<= 9.5 KB` JSON output.
---

# `proj` — Engineering Project Indexer & Cross-Document Auditor

Offline-first CLI (`proj` / `python -m proj_cli`) for multi-discipline engineering projects (PDFs, Excel `.xlsx/.xlsm`, DOCX, DWG via `cad` CLI, and `.zip` transmittals).

## Key Capabilities
- **Windows long-path safe (`\\?\`):** handles `>260`-char cloud/network paths without failures.
- **Exact content deduplication (`sha256`):** indexes each unique file once across folders, revisions, and `.zip` transmittals.
- **Safe `.zip` transmittal indexing:** indexes supported documents inside `.zip` archives using virtual paths (`archive.zip!/inner/path.pdf`) without extracting to disk, protected by zip-slip (`..` / absolute paths) and zip-bomb (entry count, size, and compression ratio) guards.
- **AutoCAD SHX PDF annotations + OCR fallback:** extracts `pdf_annot` text and `bbox` coordinates from CAD-plotted PDFs; detects scanned PDFs (0 text + 0 annots) and runs pluggable `tesseract`/`pytesseract` OCR when available (`ocr_status: "applied" | "skipped_no_engine"`).
- **Declarative JSON profiles:** ships built-in `generic`, `isa-5.1`, and `iec-61355` profiles under `src/proj_cli/profiles/`, plus `--profile <name-or-path.json>` overrides.
- **Revision awareness:** parses standard engineering doc codes, revisions, emissions, and obsolete folders to mark `is_latest=1`.
- **DWG via `cad` CLI:** converts `.dwg` -> cached `.dxf` (`cad convert`, headless) and indexes `TEXT`/`MTEXT`/`ATTRIB` with `(x, y)` coordinates.
- **AI-first JSON contract:** `proj help --json` (`<= 9.5 KB` catalog), `proj help <verb> --schema` (`< 2 KB` runnable skeletons), and strict `<= 9.5 KB` inline output guard with automatic `spillPath` across all verbs.

## Commands
- `proj help --json` — compact JSON catalog of all verbs and profiles (`<= 9.5 KB`).
- `proj help <verb> --schema` — runnable JSON skeleton (`< 2 KB`) for any verb (e.g. `proj help io-audit --schema`, `proj help bom audit --schema`).
- `proj index <dir> [--profile auto|generic|isa-5.1|iec-61355|PATH] [--with-dwg] [--no-ocr] [--workers 8] [--force] [--db PATH] [--out PATH]`
- `proj docs [--dir DIR] [--db PATH] [--profile NAME|PATH] [--latest] [--code PAT] [--type pdf|xlsx|dwg|docx] [--dups] [--limit N] [--out PATH]`
- `proj search <query> [--dir DIR] [--db PATH] [--latest|--all-revs] [--type ...] [--scope SUBSTR] [--limit N] [--out PATH]`
- `proj tag <TAG> [--dir DIR] [--db PATH] [--latest|--all-revs] [--limit N] [--out PATH]`
- `proj area <target> [--dir DIR] [--db PATH] [--latest|--all-revs] [--limit N] [--out PATH]` — trace an area or drawing: tags, cross-doc links, and missing referenced doc codes.
- `proj bom parse <catalog.xlsm|xlsx|pdf> [--filter TEXT] [--out PATH]`
- `proj bom audit <catalog.xlsm|xlsx|pdf> [--dir DIR] [--db PATH] [--profile NAME|PATH] [--scope SUBSTR] [--all-revs] [--out PATH]`
- `proj diff-rev <base> <target> [--dir DIR] [--db PATH] [--scope SUBSTR] [--all-revs] [--only drawings,tags,bom] [--limit N] [--out PATH]` — compare two indexed revisions (SQLite DBs, dirs, JSON snapshots, or in-DB emissions).
- `proj io-audit --manifest <io-manifest.json> [--dir DIR] [--db PATH] [--scope SUBSTR] [--all-revs] [--strict] [--out FILE]` — cross-check indexed PDF/Excel/DWG tags, addresses, and directions against `io-manifest/v1` (`ADDRESS_MISMATCH`, `DIRECTION_MISMATCH`, `MISSING_IN_DOCS`, `MISSING_IN_PLC`).
- `proj report [dir] [--scope SUBSTR] [--memorial PATH] [--profile auto|generic|isa-5.1|iec-61355|PATH] [--format md,csv,html,json] [--out-dir DIR] [--all-revs] [--with-crops] [--max-crops N] [--db PATH]` — generate canonical IR + `report.md`, CSVs, offline 3-pane `report.html`, and `report_model.json`.
- `proj open <report.html|dir> [--port 0] [--no-browser]` — serve `report.html` on `127.0.0.1` for native OS file opening.
- `proj crop <pdf> --page N (--match TEXT | --bbox x0,y0,x1,y1) [--pad 120] [--dpi 200] [--out PATH]`
