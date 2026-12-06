# Handoff · START CLI portfolio · 2026-12-06 (after releases)

## Goal
CLIs as AI tools (plan `.handoff/plan.md`) and ship-ready for the demo videos. Reply in Portuguese. Autonomy granted: decide, do not ask; the ask-list in ~/.claude/CLAUDE.md still applies.

## State
- HEAD: `9f190a4` (parent; submodule pointers NOT bumped yet, parent is ahead 13 unpushed). Child HEADs: cli `6f9f2e8` (ahead 12, unpushed), cad `1cc3522`, solid `607a0fd`, revit `1e28819`, tia `34a6038`, codesys `dd2ed79` (the five products are pushed by the release engine).
- RELEASED 2026-12-06: tia v3.11.0, cad v0.13.0, solid v0.37.0, revit v0.4.0, codesys v0.6.0 (R2, site deploy, GitHub release, tag). Site repo `C:\site` HEAD `3e80118`.
- Live state: SOLIDWORKS 2026, AutoCAD 2027, Revit 2027.4, TIA Portal V21 still open on this PC: close them. Session user is `Carlos_Ortiz` (not elevated; UAC cannot be answered remotely).
- Zips + runbook for the clean-user test staged in `C:\Users\Public\Downloads\teste-2026-12-06\` (LEIA-ME.md, 5 zips, clean-machine-test.ps1). Test user `tia-cliente` (no password, last logon 2026-10-19). Waiting for the owner to be at the PC.
- Done this session: solid `help --json` + `help VERB --schema` + `scripts/field-bench.ps1` (92/92, max 2656 B; plan step 2 ticked); tia init offers to add the user to `Siemens TIA Openness` via UAC (`Request-OpennessGroup`, init.ps1); `uninstall.cmd` in all 5 repos (CRLF, escaped parens fix); installers keep the window open (`Wait-Key`, CLI_NO_PAUSE from install.cmd) in cli/dist install-from-zip + `C:\site\src\install.mjs`; uninstall removes the product integration (cad bundle) only when the home var points at this folder; CHANGELOG entries; test-all + test-dist green.
- In progress: nothing.

## Decisions (and why)
- Version policy this round: new feature = minor bump (tia 3.11.0, solid 0.37.0, cad 0.13.0, revit 0.4.0, codesys 0.6.0).
- Real uninstall on this PC rejected: checkouts are dev git folders, the commercial installer refuses them, and uninstall would drop PATH/home vars, tia tasks + Openness entries (UAC), cad bundle. Use the clean user instead.
- Won't fix now (unchanged): package signature (#4), CommercialLicense unification (#5), unify feedback redactor (#13).

## Next steps (ordered)
1. Owner at the PC: run the clean-user flow per LEIA-ME.md (install.cmd, window stays open, Openness group prompt + UAC, tia diag, uninstall.cmd S, reinstall keeps license). First remove `tia-cliente` from the group: `net localgroup "Siemens TIA Openness" tia-cliente /delete` (admin). Read `resultado-*.txt`, fix findings, patch-release if needed.
2. Plan step 3 (solid `rules-check` + headless PNG `preview`): read `cad/.handoff/twin-cli-playbook.md` pillars and `cad/src/Cad.Core` rules-check, then `solid/src/Solid.Cli/Help.cs` (Schema/IndexJson added at ~L466-L530). Steps 3 and 6 (revit doctor) are disjoint repos.
3. Bump the parent's submodule pointers and push (`git add cli cad solid revit tia codesys` then commit/push) when the owner agrees; also push cli (ahead 12).
4. Owner decisions pending: #11 employee names in the public cad video, #12 dirty parent repo, ACTIVATION_KEY in clear in `C:\site\.dev.vars`.

## Briefing (step 1)
- Facts: release engine = `pwsh <repo>/scripts/release.ps1 --version X --apply --yes` (dry-run without --apply; preflight needs clean tree + non-empty `## [X]` in CHANGELOG.md). Run releases sequentially (all touch the site repo). Logs of this round in `%TEMP%\rel\*.log`.
- Works: sandbox uninstall.cmd test: `cmd /c "echo N| <path>\uninstall.cmd"` from PowerShell (not git bash: path resolution); `echo S|` applies. Dry-run of any `scripts/uninstall.ps1` is safe. Gates: `pwsh cli/scripts/test-dist.ps1`, `pwsh cli/scripts/test-all.ps1`, per repo `pwsh scripts/rebuild.ps1`. Solid bench: `pwsh scripts/field-bench.ps1` (opens proj/Asm1.SLDASM, needs SOLIDWORKS running).
- Traps: `C:\site\src\install.mjs` is CRLF (match `\r\n` in replaces); cmd.exe blocks break on unescaped `)` in echo inside `if (...)`; Python edits of PowerShell with backslashes need raw strings (use a script file, not a heredoc one-liner); RTK `grep` mangles patterns (use /usr/bin/grep); `$(case ...;;)` in a bash command line breaks the RTK rewrite; `sync.ps1 --apply` copies cli/dist scripts into the 5 repos (tia keeps its own uninstall.ps1).
- Unverified: real `install.cmd`/`irm | iex` with an interactive window, the Openness group prompt with real UAC, Wait-Key interactive behavior, post-deploy live `irm https://startautomation.com.br/<product>/install.ps1`.

## Key files
- `.handoff/plan.md` — open steps 3-9 (step 2 closed); `cli/docs/ROADMAP-AI-TOOLS.md` — roadmap
- `tia/scripts/init.ps1` (Get-OpennessGroupAction / Request-OpennessGroup before Get-CheckReport), `*/docs/comercial/uninstall.cmd`, `cli/dist/scripts/{install-from-zip,uninstall}.ps1`, `C:\site\src\install.mjs`
- `solid/src/Solid.Cli/Help.cs` (Schema, IndexJson), `solid/scripts/field-bench.ps1`

## First call
cd C:/Users/Carlos_Ortiz/.agents/skills; echo "=== 1 ==="; for r in . cli cad solid revit tia codesys; do echo "$r $(git -C $r status -sb | head -1 | cut -c1-50)"; done; echo "=== 2 ==="; tasklist | /usr/bin/grep -ioE "^(SLDWORKS|acad|Revit|Siemens.Automation.Portal)\.exe" | sort -u; echo "=== 3 ==="; ls /c/Users/Public/Downloads/teste-2026-12-06 | head -12; echo "=== 4 ==="; net localgroup "Siemens TIA Openness" 2>&1 | tail -6 | cut -c1-60

## Open / blockers
- Clean-user test needs the owner physically (or an RDP session with UAC) at the PC.
- Owner decisions: push parent + cli, #11, #12, ACTIVATION_KEY.

## Skills
- cli
- onecall

## Effort
medium for step 1 of the plan (solid rules-check) — port of a known pattern. For the clean-user run, low: follow LEIA-ME.md and read the transcripts.
