# Revit-CLI (`rvt`) — twin bootstrap map · 2026-12-03

Fifth twin, modelled on `AutoCAD-CLI` (`cad v0.11.0`, gold reference) and
`cad/.handoff/twin-cli-playbook.md`. Unlike the other twins it is born with the 8 pillars, not
retrofitted. ("Havit" in the request = Revit; confirmed by the user.)

## 0. Blockers before any live work

- **Revit is not installed here** (only AutoCAD 2027). Full Revit is required: **Revit LT has no
  API** and cannot load add-ins. Ring 0 and the build can start without it (see §3, Option A).
- Test models: Autodesk sample projects (`rac_basic_sample_project.rvt` and similar ship with the
  install) plus a disposable `ZZ_TESTE_*` copy. Never a client model; never Design Automation
  (cloud APS uploads the model, so client data leaves the machine).

## 1. Identity (mirrors the site matrix in `12-Site-Institucional/AGENTS.md`)

| Field | Value |
|---|---|
| Product / command | `Revit-CLI` / `rvt` (short, no clash with `Revit.exe`) |
| Private repo, checkout | `Codyte/revit-cli`, `~/.agents/skills/revit` |
| Showcase (public) | `Codyte/Revit-CLI` (unrelated history, same rule as `tia`) |
| Site | `src/pages-revit.mjs`, URL `/revit-cli/`, vars prefix `REVIT_`, KV `revit-pool:`, licence `revit.lic` |
| Release | `scripts/release.config.json` (`productId: "revit"`, `zipPrefix: "revit-cli"`) + add `revit` to `--product` in the canonical `release.ps1` |
| Forbidden in zip | `RevitAPI.dll`, `RevitAPIUI.dll`, `AdWindows.dll`, `rvt.lic` |

## 2. Rings: what changes against `cad`

Revit has **no out-of-process API** (no COM, no ROT, no `accoreconsole`). Every API call runs
in-process, inside a valid API context. So the cad Ring 1C design becomes the main path.

| Ring | `cad` | `rvt` |
|---|---|---|
| 0 offline | DXF engine, specs, KB | `.rvt`/`.rfa` OLE `BasicFileInfo` stream (version, worksharing, central path) in pure net48; IFC (STEP text) read + QA; specs, KB, `feedback`, `licenses` |
| 1A live, zero plugin | late-bound COM via ROT | **none** (no equivalent) |
| 1B headless | `accoreconsole.exe` + `NETLOAD` | `Revit.exe /journal` launched minimized, add-in drains a job queue then closes; slow cold start (~30–90 s), so batch everything |
| 1C live in-process | `Cad.Plugin` bundle + named pipe | `Rvt.Plugin` via `.addin` manifest in `%APPDATA%\Autodesk\Revit\Addins\<year>\` (user space, zero UAC) + named pipe `\\.\pipe\RevitCli.<PID>` + `ExternalEvent` to reach the API thread |

## 3. Projects (copy `cad/src` layout)

- `Rvt.Core` (net48, zero Autodesk DLLs): envelopes, `Out`/`OutputGuard` (9.5 KB cap), `Feedback`,
  `CommercialLicense`, `Policy`, `NearMatch`, `KnowledgeBase`, specs. Copy, rename, keep tests.
- `Rvt.Cli` (net48 x64): `Dispatch`, `Help` (`help --json`, `help <verb> --schema` from day 0),
  `Program` (mutex, `KnownOptions` from help lines).
- `Rvt.Plugin`: references `RevitAPI`/`RevitAPIUI` with `<Private>false</Private>`, auto-detected
  install dir (cad Q2 Option A). **TFM per Revit year:** 2024 and older `net48`; 2025–2026 `net8.0-windows`;
  2027: verify before coding (cad found AutoCAD 2027 on .NET 10, the same may hold). One `.addin` per year.
- `Rvt.Shim` + `scripts/rvt.ps1`: same session 0/1 crossing as `tia`/`cad`.
- `Rvt.Tests`: offline only (Ring 0 + contracts).

## 4. Invariants to write into `AGENTS.md` §4 on day 1

1. **Address elements by `UniqueId`**, never by `ElementId` (cad: `Handle`, never index).
2. **Dry-run is a real `Transaction` rolled back** (Revit gives a true preview for free);
   `--apply` commits. `TransactionGroup` = one atomic `batch`.
3. **Worksharing:** never `SynchronizeWithCentral` or relinquish without `--confirm`; detach on scratch copies.
4. One live call at a time per Revit process (single API thread, like tia's single session).
5. Same user, same elevation between `rvt.exe` and `Revit.exe`.
6. Zero Autodesk DLLs in the tree or the zip.
7. Revit modal dialogs (missing links, upgrade prompts, warnings) block the API thread: handle
   `DialogBoxShowing` + `FailuresProcessing` in the add-in and report them in the envelope.

## 5. First verbs (v0.1 → v0.3)

| Milestone | Verbs |
|---|---|
| v0.1 Ring 0 | `env`, `licenses`, `file-info` (BasicFileInfo), `ifc-summary`, `help --json/--schema`, `feedback`, `version` |
| v0.2 live read | `status`, `doc-info`, `levels`, `views`, `sheets`, `categories`, `elements --category`, `params`, `schedules`, `warnings`, `links`, `worksets`, `families` |
| v0.3 write + output | `param-set`, `type-set`, `sheet-create`, `view-place`, `schedule-export`, `export pdf|ifc|dwg|png`, `purge`, `batch` |
| v0.4 compiler | `building-build`: **reuse `cad` `BuildingSpec` JSON** (grid, level, wall + openings, column, beam, slab, stair) compiled to native Revit elements; same spec, two outputs (DWG and RVT) |
| v0.5 QA | `rules-check` (model warnings, unplaced rooms, unjoined walls, empty mandatory params, sheet/titleblock checks) + `preview` PNG via `ExportImage` |

## 6. Order of work (playbook §4 adapted)

1. Create repo from `cad` skeleton (scripts: `init`, `rebuild`, `pack`, `release`, `telemetry`,
   `friction`, `field-bench`, `docs-contract-check`, `gen-verbs`); strip DXF/COM code.
2. Ring 0 + help/schema + feedback + offline tests green **without Revit**.
3. Install Revit (trial or licence), build `Rvt.Plugin`, prove pipe + `ExternalEvent` round trip.
4. v0.2 read verbs, then `field-bench.ps1` on the sample project (all verbs ≤ 9.5 KB, 0 crashes).
5. Ring 1B journal launcher + `batch`.
6. v0.3–v0.5, then Blind Replay on `flash` (zero escape hatch: no Dynamo, no pyRevit, no macros).
7. Site Part A (page, `products.mjs`, EULA §7.8, KV pool), showcase repo, release dry-run;
   `--apply` only after the user says yes.

## 7. Open questions (decide at step 3, with Revit installed)

- Revit 2027 runtime TFM and whether one `net8.0-windows` build loads in 2025–2027.
- Journal-driven Ring 1B: does the licence allow unattended launch (Named User licence sign-in)?
- Whether Autodesk ships a local Revit MCP server like the AutoCAD one installed here; if so,
  evaluate it as competitor/reference, not as a dependency.
