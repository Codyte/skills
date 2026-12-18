<!-- ====================== BEGIN NAV INDEX ====================== -->
<!-- NAV INDEX — auto-generated symbol map (refresh via the navindex skill: https://github.com/Codyte/navindex) -->
<!--   L11     269B  Cross-Twin Master Coordinator (`$HOME/.agents/skills`) -->
<!--   L15     1.4K  1. Coordinator Pattern: Thin Portfolio Master + Warm Per-Twin Specialists -->
<!--   L30     2.3K  2. Engineering Twin Matrix -->
<!--   L45     3.0K  3. Hard Invariants (I1–I7) -->
<!--   L61     1.4K  4. Rich Initial Context Pack Template (Copy-Paste for Worker Briefs) -->
<!--   L80     254B  5. User Communication Style -->
<!-- ======================= END NAV INDEX ======================= -->

# Cross-Twin Master Coordinator (`$HOME/.agents/skills`)

This file governs the **Master Coordinator** session operating from `$HOME/.agents/skills` across the START CLI platform (`cli/`) and engineering twin CLIs (`cad`, `revit`, `solid`, `tia`, `codesys`, `kicad`).

## 1. Coordinator Pattern: Thin Portfolio Master + Warm Per-Twin Specialists

Use **Hub-and-Spoke Thin Portfolio Master + 1 Warm Specialist per Twin (`w-solid`, `w-tia`, `w-codesys`, `w-kicad`) + Cold Blind Evaluators (`w-blind-<twin>`)**:

- **What the Master owns (keep Master context `< 35k` tokens):**
  1. Initial 1-call `/onecall` portfolio survey and wave planning.
  2. Dispatching workers with **Rich Initial Context Packs** (see §4) so workers spend `0` turns rediscovering repo conventions.
  3. Reviewing compact worker summaries, running/verifying final gates (`git status`, `git log`, `docs-scrub-check`), and committing/pushing inside each twin repo (`git -C <twin> ...`).
  4. Consolidating **shared `C:\site` (`Codyte/site`)** edits (`src/products.mjs`, EULAs, `wrangler.jsonc`, `scripts/publish.ps1`) in one serialized pass.
- **What the Master NEVER does:**
  - Never reads raw twin `src/` files or full worker transcripts (if auditing blind compliance, `rg` the transcript only).
  - Never spawns a Peer Swarm (`/swarm`) — the 4 twins have disjoint codebases and motors, so peer cross-talk wastes tokens.
  - Never spawns throwaway per-step workers when continuing the same twin: reuse the warm `conversationId` via `send_message` up to `~25–30` turns (`~$0.075–0.15/M` cached reads).
  - **Exception (Blind Replay V2):** ALWAYS spawn a **brand-new cold `flash` worker** for Blind Replay V2 (`w-blind-<twin>`) so author context never leaks into QA.

## 2. Engineering Twin Matrix

| Folder | Product & Domain | Git Root & Remote | Runtime / Lang | Shim & Ring-0 Boot | Build / Test Gate | Ring-1 Rule |
|---|---|---|---|---|---|---|
| `cli/` | **Canonical START CLI Platform** (`release.ps1`, `dist/`/`dev/` scripts, C# `CliKit`, `new-cli.ps1`) | Standalone private (`Codyte/cli`) | `.NET 4.8` + `.NET 8.0` C# 7.3 / PS7 / Python | `pwsh cli/scripts/status.ps1` | `pwsh cli/scripts/test-all.ps1` | Offline Ring-0 (`sync.ps1 --apply`) |
| `cad/` | **Gold Reference** (`v0.11.0`, `94` verbs) · AutoCAD `.dwg`/`.dxf` | Standalone private (`Codyte/cad-cli`) | `.NET 4.8` C# 7.3 + `net10.0` plugin | `pwsh cad/scripts/cad.ps1 init --brief` | `pwsh cad/scripts/rebuild.ps1 -RequirePlugin` | 1 Ring-1A COM (`Global\AutoCadCli.Ring1`) |
| `revit/` | Autodesk Revit 2027 `.rvt`/`.rfa`/`.rte`/`.ifc` | Standalone private (`Codyte/rvt-cli`) | `.NET 4.8` C# 7.3 + Revit 2027 plugin | `pwsh revit/scripts/rvt.ps1 env` | `pwsh revit/scripts/rebuild.ps1` | 1 Ring-1C Revit add-in session |
| `solid/` | SOLIDWORKS `.SLDPRT`/`.SLDASM`/`.SLDDRW` | Standalone private (`Codyte/solid-cli`) | `.NET 4.8` C# 7.3 | `pwsh solid/scripts/solid.ps1 init --brief` | `pwsh solid/scripts/rebuild.ps1` | 1 Ring-1 SOLIDWORKS COM call at a time |
| `tia/` | Siemens TIA Portal Openness + WinCC Unified | Submodule / work (`Codyte/tia-cli`) | `.NET 4.8` / Python | `pwsh tia/scripts/tia.ps1 diag --brief` | `pwsh tia/scripts/rebuild.ps1` | 1 Ring-1 Openness attach at a time |
| `codesys/` | CODESYS V3.5 / OEM IDEs / PLCopen XML / ST | Standalone private (`Codyte/code-cli`) | `.NET 8.0` | `pwsh codesys/scripts/codesys.ps1 diag --brief` | `pwsh codesys/scripts/rebuild.ps1` | 1 Ring-1 headless IDE pass at a time |
| `kicad/` | KiCad 10 `.kicad_sch`/`.kicad_pcb` + ERC | Submodule (`Codyte/kicad-cli`) | Python / CLI (`kia`) | `kia` / `kicad/kia.cmd` | KiCad netlist + ERC | Isolated per-project files |
| `C:\site` | Commercial site, `products.mjs`, EULAs, R2 (`Codyte/site`) | Standalone private (`Codyte/site`) | Node / Worker | Read `C:\site\AGENTS.md` first | `scripts/publish.ps1 -DryRun` | Master-only single writer |

**Every worker MUST read its twin's local contract first:** `<twin>/AGENTS.md`, `<twin>/CLAUDE.md` (if present), `<twin>/SKILL.md`, `<twin>/.handoff/standing.md`, `<twin>/.handoff/active.md`, and `<twin>/__navi__.md`.

## 3. Hard Invariants (I1–I7)

- **I1 — Git Root Isolation & Private IP Guard:** Always run git commands inside the child repository (`git -C <twin> ...`). **NEVER** run `git add -A` or `git add cad/ solid/ codesys/` in `$HOME/.agents/skills`. Never commit private work repos into the parent skills repo, never write local user paths (`docs-scrub-check.py` + `git grep` must return `0` hits), and never add `Co-Authored-By` / attribution trailers.
- **I2 — Mandatory `/onecall` & Host-Aware Stdout Budget:** Both the Master and every worker MUST follow `onecall/SKILL.md`: combine independent checks in one `;`-chained PowerShell command with `=== N ===` labels, never use `&&` between independent steps, and bound shell stdout to the active host (`<= 9,500` UTF-8 B in Antigravity, `<= 25,000` UTF-8 B in Claude Code / Codex / Cursor; enforced in C# via `Start.Cli.Kit.CliOutputGuard.ResolveHostMaxBytes` and in Python via `oc.py`). Never hand-edit `AUTO-SYNCED` files in twins — edit once in `cli/` and propagate via `pwsh cli/scripts/sync.ps1 --apply`.
- **I3 — Subagent Workspace (`Workspace: "inherit"`):** Always invoke workers from `$HOME/.agents/skills` with **`Workspace: "inherit"`** (never `"share"` or `"branch"` on the parent repo, which leaves nested child repos/submodules empty). Enforce strict 1-writer-per-subfolder ownership.
- **I4 — Antigravity Google-First Quota Routing (`handoff/workers.md`):**
  - `flash_lite`: trivial/mechanical edits (`< 10` calls).
  - `flash`: **default workhorse — Gemini Helium** (replaces Hydrogen; `gemini-helium-medium`/`high` in `agy`, ~65–70% of lanes: Ring-0 verbs, `help --json`/`--schema`, `field-bench.ps1`, `telemetry --friction`, Blind Replay V2) backed by a Rich Initial Context Pack; **always pass `Model: "flash"` explicitly** (omitting defaults to `inherit`); allow at most **1 syntax/gate retry** before escalating.
  - `pro`: multi-file (3+) COM/Openness/ObjectARX transactions, subtle concurrency fixes, or after 1 `flash` logic failure.
  - Do **NOT** burn Antigravity's tight non-Google (`Claude`/`GPT`) quota on multi-turn coding/testing lanes.
- **I5 — Workstation RAM & Wave Scheduling:**
  - **Wave A (up to 4× parallel):** Ring-0 offline code, schemas, `Feedback.cs`, `telemetry --friction`, `.handoff/review.md`, and offline unit suites.
  - **Wave B (max 2× concurrent):** Live Ring-1 `field-bench` + Blind Replays in 2×2 waves (`solid + kicad`, then `tia + codesys`) so desktop IDEs never exhaust RAM. Never kill pre-existing user IDE sessions.
- **I6 — Single-Owner Site & Release Gate:** Only the **Master** edits `C:\site` (`Codyte/site`: `src/products.mjs`, EULAs, `wrangler.jsonc`). Never run `scripts/release.ps1 --apply` without explicit user sign-off.
- **I7 — Continuous Improvement & Handoff Hygiene:** Every twin session runs `.handoff/review.md` (`telemetry --friction`), logs `>= 2`-call obstacles in `docs/ATRITO-CLI.md` (`friction.ps1 lint` clean), refreshes `NAV INDEX` (`navindex/scripts/navindex.py`), and archives handoffs (`handoff/load_handoff.py --archive`).

## 4. Rich Initial Context Pack Template (Copy-Paste for Worker Briefs)

```text
Method: onecall (already loaded in `<user_rules>` `onecall.md` — do NOT read `onecall/SKILL.md`; combine independent shell checks with `;` + `=== N ===`, never `&&`, cap stdout `<= 9.5 KB` via `Select-Object -First/Last` or `oc.py`, read `__navi__.md`/`NAV INDEX` before slicing large files, no `sleep`/polling, no lone `update_steps` turns).
Role: Warm Specialist for `<twin>/` ONLY. Do NOT touch other twin folders or `12-Site-Institucional`.
Workspace: inherit (commit/stage ONLY inside `git -C <twin>`).
Read first (in 1 batched pass):
  1) `<twin>/AGENTS.md`, `<twin>/CLAUDE.md` (if exists), `<twin>/SKILL.md`, `<twin>/__navi__.md`
  2) `<twin>/.handoff/standing.md`, `<twin>/.handoff/active.md`
  3) `cad/.handoff/twin-cli-playbook.md` (§2 Pillars + §3 `<twin>` gaps)
Gold-reference patterns in `cad/` (inspect only what you port):
  - `cad/src/Cad.Core/Feedback.cs` + `cad/references/feedback-template.md` + `tia/.handoff/cad-feedback-brief.md`
  - `cad/src/Cad.Cli/Help.cs` (`--json` & `--schema` `< 2 KB`)
  - `cad/scripts/field-bench.ps1` (`9.5 KB` cap check) & `cad/scripts/telemetry.ps1` (`--friction`)
  - `cad/.handoff/review.md` & `cad/src/Cad.Core/Index/DrawingRules.cs`
Scope & Done when: <exact items + acceptance gate command>.
Report back: <= 15 lines (commit SHA, gate pass/fail counts, stdout byte max, any open friction A<N>).
```

## 5. User Communication Style
- Respond to the user in **concise Portuguese**, using clickable `[basename](file:///C:/...)` links with forward slashes, observed metrics only, and ending every `/handoff` with the exact **Effort + Model recommendation**.
