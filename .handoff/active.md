# Handoff · START CLI portfolio · 2026-12-06 (roadmap: CLIs as AI tools)

## Goal
Turn each CLI (tia, cad, solid, revit, codesys, kicad) into a tool an AI uses in one call, safely, with bounded output and self-proof. Reply in Portuguese. Autonomy granted: decide, do not ask; the ask-list in ~/.claude/CLAUDE.md still applies.

## State
- HEAD: `b6518a6` (parent); children ahead of origin, nothing pushed, nothing released: cli (roadmap doc committed), cad, revit, tia, solid, codesys, onecall `9b52db8`, handoff `edac7eb`.
- Live state: SOLIDWORKS 2026, AutoCAD 2027, Revit 2027.4 and TIA Portal V21 (scratch copy of proj/Demo.empty under the session scratchpad) are still open: close them. tia init is green. Connector "Claude Docs" disabled on the account (never used); re-enable from the composer + menu if needed.
- Done this session: release-chain plan closed (0 open, archived); feedback verbs verified in 5 CLIs and bare-token redaction fixed; revit add-in slot reuse (313c218) and startup log + `rvt status` reason (e021002); onecall measurement (measure.py 43090f8), depends()/audit fixes (9b52db8), handoff `--tick` boundary nudge (edac7eb). Findings: fixed prefix ~87k tokens, cache reads 61% of cost, tool results 29% of window growth, lone read-after-read 2% of requests.
- In progress: nothing. New plan `.handoff/plan.md` has 9 open steps.

## Decisions (and why)
- Roadmap order: clean-machine proof first (the customer path is only sandbox-tested), then solid (largest gap vs the playbook), tia depth, revit doctor, codesys second OEM, kicad, blind replay. Rationale in cli/docs/ROADMAP-AI-TOOLS.md.
- Won't fix now (unchanged): package signature (#4), CommercialLicense unification (#5), unify feedback redactor (#13, when a fifth edit is needed).
- Do not trim caveman/ponytail hook text or owned skill descriptions: <3% of the prefix, risk to triggering. The prefix is mostly harness-provided; reduce by disabling unused connectors/plugins and by handing off at step boundaries above ~100k.

## Next steps (ordered)
1. Clean-machine proof parked (user remote, no reboot); plan step 1 dropped, reopen when at the machine. Close open IDEs when the user is done.
2. Start plan step 2 (solid schema + field-bench): read `cad/.handoff/twin-cli-playbook.md` section 2 pillars 1-2 and `cad/src/Cad.Cli/Help.cs` as the reference, then `solid/src/Solid.Cli`. Steps 2/3 (solid) and 6 (revit) touch disjoint repos and can run as parallel lanes.
3. After 2-3 sessions re-run `python onecall/scripts/measure.py --since <date> --gate`; compare first-request window (87k), last-request p50 (230k), gate fires (57), cache_read share (61%).
4. Owner decisions pending: push local commits; #11 employee names in the public cad video; #12 dirty parent repo; ACTIVATION_KEY in clear in C:\site\.dev.vars.

## Briefing (step 1)
- Facts: roadmap table and per-CLI items in `cli/docs/ROADMAP-AI-TOOLS.md`; the capability matrix is grep-based and marks solid `--schema` as unverified (check `solid help --json` and the solid CLI source before building). Playbook: `cad/.handoff/twin-cli-playbook.md` (pillars section 2, gap matrix section 3, recipe section 4).
- Works: per-repo gate `pwsh scripts/rebuild.ps1`; portfolio `pwsh cli/scripts/sync.ps1 --check`; kit tests `dotnet run --project cli/csharp/CliKit.Tests -f net8.0`; live probes this session: `solid.ps1 info`, `cad.ps1 plugin-status`, `revit/scripts/rvt.exe status`, `tia.ps1 info`, `codesys.ps1 tree --project <copy> --max-depth 2`.
- Traps: Bash heredocs through the tool layer halve backslashes (a `\\n` became a real newline in C#/Python source; use the Edit tool for escapes); RTK `grep` mangles patterns (use /usr/bin/grep); solid `feedback --file` only reads under solid/workspace; python on Windows needs utf-8 explicit for non-ASCII; computer-use is unavailable over Remote Control (Revit prompts were answered with UIA + SendMessage BM_CLICK on the button hwnd); the `sleep N` foreground pattern is blocked, use a PowerShell polling loop; tia ring 1 needs the Portal open and the shim (`tia.ps1`), never `tia.exe`.
- Verified 2026-12-06 (solid, via `pwsh -NoProfile -File scripts/solid.ps1`, not bash): `help --json` prints text, not JSON; `help <verb> --schema` returns only Usage/Summary (no skeleton); `help --index` and `help <verb> --usage` exist; `spec-check` verb exists (src/Solid.Core/Spec/SpecCheck.cs). So plan step 2 is real work. Unverified: solid field-bench/rules-check/preview status; the licensed path live (no tia.lic here); clean-machine install; CI for tia/codesys; whether disabling Claude Docs shrinks the first-request window (measure next session).

## Key files
- `cli/docs/ROADMAP-AI-TOOLS.md` — this roadmap; `cli/docs/BACKLOG-2026-12-05.md` — rows 1-13 with decisions and live evidence
- `cad/.handoff/twin-cli-playbook.md` — pillars, gap matrix, 7-step recipe; `cad/scripts/field-bench.ps1`, `cad/src/Cad.Cli/Help.cs` — reference implementations
- `onecall/scripts/measure.py`, `onecall/SKILL.md` — measurement and the cost findings

## First call
cd C:/Users/Carlos_Ortiz/.agents/skills; echo "=== 1 ==="; for r in . cli cad solid revit tia codesys; do echo "$r $(git -C $r status -sb | head -1 | cut -c1-50)"; done; echo "=== 2 ==="; tasklist | /usr/bin/grep -ioE "^(SLDWORKS|acad|Revit|Siemens.Automation.Portal)\.exe" | sort -u; echo "=== 3 ==="; ls solid/src | head -8; ls solid/scripts | head -20 | tr '\n' ' '

## Open / blockers
- User decisions: clean-machine route (reboot), push, #11, #12, ACTIVATION_KEY.

## Skills
- cli
- onecall

## Effort
medium for step 2 — port of a known pattern. Raise to high if solid has no machine-readable help at all and the verb table must be reshaped first.
