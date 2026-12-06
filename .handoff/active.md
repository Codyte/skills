# Handoff · START CLI portfolio · 2026-12-06 (release-chain plan closed)

## Goal
Solid, trustworthy CLI base (user: "base realmente solida e confiavel"). Reply in Portuguese. Autonomy granted: decide, do not ask; the ask-list in ~/.claude/CLAUDE.md still applies.

## State
- HEAD: `1be6d58` (parent, unchanged, 6+ ahead of origin). Children ahead of origin: cli `38b2455` (9), cad `ddf3e47` (5), revit `fa7592c` (4), tia `40f29d8` (2), solid `9abd71c` (1), codesys `081497a` (1). Nothing pushed, nothing released.
- Live state: SOLIDWORKS 2026, AutoCAD 2027, Revit 2027.4 (add-in loaded, "Sempre carregar" accepted) and TIA Portal V21 (scratch copy of proj/Demo.empty in the session scratchpad) are open. tia init is green (tasks + whitelist). Close the IDEs when done.
- Done this session: plan "trustworthy release chain" fully ticked (0 open). Steps 1, 2, 3 were already built; 4 and 5 are recorded Won't fix now (cli/docs/PACKAGE-AUTHENTICITY.md, COMMERCIAL-LICENSE-DIFF.md); 6 live-validated solid, cad, revit, tia, codesys (evidence in cli/docs/BACKLOG-2026-12-05.md row 9). Feedback verbs verified in all 5 CLIs; bare tokens (ghp_, sk-, AKIA, Bearer, JWT) are now redacted (kit + cad/revit/tia legacy redactors, c88af31 and siblings). revit: install-addin reuses the slot of an identical dll (313c218); add-in writes %LOCALAPPDATA%\revit-cli\plugin-<pid>.log and `rvt status` says why it is not loaded (e021002).
- onecall/handoff work (after the plan closed): measure.py (onecall 43090f8) showed call-count is NOT the lever: fixed prefix ~87k tokens (tool schemas ~35k, system ~8k, skill listing capped at 30k chars, MCP/deferred/agent listings, CLAUDE.md, SessionStart hooks ~4k), cache reads 61% of cost, tool results only 29% of window growth, lone read after lone read = 2% of requests. Fixed in onecall 9b52db8: depends() ignores flags/bounds and same-program reruns (gate replay 24 -> 57 fires on 10,982 requests), audit.py counts unlabelled multi-piece as batched (15% -> 77%). handoff edac7eb: `--tick`/`--drop` print a one-line handoff-boundary nudge when the window is >=100k. NOT done, by decision: trimming caveman/ponytail hook text (~1.3k tokens) and owned skill descriptions (~1k tokens): under 3% of the prefix, risk to triggering. The prefix is mostly harness-provided (tools, system prompt); session length (hand off at step boundaries above ~100k) is the real lever.
- In progress: nothing.

## Decisions (and why)
- Backlog #2 superseded by tia c17bac1 (A340 option 3); residual on opt-in dev machines accepted, needs signing/admin-only runtime to close.
- #4 signature and #5 CommercialLicense unification: Won't fix now (gain small, lockout risk, no live validation). Triggers in the two docs.
- #13 (new row): cad/revit/tia keep their own feedback redactor beside the kit; migrate when a fifth edit is needed.
- codesys `init -Check` message was already explicit; no change.
- IP addresses are not redacted in feedback: user said not needed.
- Clean-machine install deferred by owner: no Hyper-V, no Windows Sandbox, Docker is Linux-only here.

## Next steps (ordered)
0. After 2-3 sessions, re-run `python onecall/scripts/measure.py --since <date> --gate` and compare: window p50 last-request (230k), gate fires (57), cache_read share (61%).
1. Close the open IDEs (SolidWorks, AutoCAD, Revit, TIA Portal) if the user is done.
2. Owner decisions pending: push the local commits (parent + 6 children); #11 employee-name labels in the public cad demo video; #12 dirty parent repo; ACTIVATION_KEY in clear in C:\site\.dev.vars.
3. Before the next release: clean-machine install proof (enable Windows Sandbox = reboot, or a VM), then `pwsh scripts/release.ps1` dry-run per product.
4. Revit: run `scripts/install-addin.ps1` + restart Revit to load the plugin with the startup log (the open Revit still runs the previous dll).

## Briefing (step 1)
- Facts: backlog = cli/docs/BACKLOG-2026-12-05.md rows 1-13; rows 2, 4, 5, 9 carry dated decisions/evidence. Plan file `.handoff/plan.md` has 0 open steps.
- Works: gate per repo `pwsh scripts/rebuild.ps1`; cli kit tests `dotnet run --project csharp/CliKit.Tests -f net8.0` (109 asserts); portfolio `pwsh cli/scripts/sync.ps1 --check` (0 drift); onecall audit `python onecall/scripts/audit.py --since 2026-12-06` (today: batched 70 vs single 404 = 15%, p50 context 161k; baseline 14% / 134k).
- Traps: Bash heredocs through the tool layer halve backslashes (`\\n` became a real newline in a C# string; use the Edit tool for escapes); RTK `grep` mangles patterns (use /usr/bin/grep); solid `feedback --file` only reads under solid/workspace; python on Windows needs utf-8 explicit for non-ASCII; computer-use is unavailable over Remote Control; Revit modal prompts can be answered with UIA + SendMessage BM_CLICK on the button hwnd (SendKeys and Invoke fail).
- Unverified: CI for tia/codesys; licensed path live (no tia.lic here); clean-machine install; the new Revit plugin log on a live Revit.

## Key files
- `cli/docs/BACKLOG-2026-12-05.md`, `cli/docs/PACKAGE-AUTHENTICITY.md`, `cli/docs/COMMERCIAL-LICENSE-DIFF.md` — decisions and evidence
- `cli/csharp/CliKit/CliFeedbackEngine.cs` — shared redactor; `cad/src/Cad.Core/Feedback.cs`, `revit/src/Rvt.Core/Feedback.cs`, `tia/src/Tia.Core/CliDiagnostics.cs` — legacy redactors
- `revit/src/Rvt.Core/Plugin/PluginLog.cs`, `revit/scripts/install-addin.ps1`

## First call
cd C:/Users/Carlos_Ortiz/.agents/skills; echo "=== 1 ==="; for r in . cli cad revit tia solid codesys; do echo "$r $(git -C $r status -sb | head -1 | cut -c1-60)"; done; echo "=== 2 ==="; tasklist | /usr/bin/grep -ioE "^(SLDWORKS|acad|Revit|Siemens.Automation.Portal)\.exe" | sort -u

## Open / blockers
- User decisions: push, #11, #12, ACTIVATION_KEY, clean-machine route.

## Skills
- cli

## Effort
low for step 1 (close apps, check status). Raise to medium if the user picks the clean-machine route or the release.
