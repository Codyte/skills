# Plan · CLIs as powerful AI tools · opened 2026-12-06
Detail and rationale: `cli/docs/ROADMAP-AI-TOOLS.md` (sections A-G). Gate per repo: `pwsh scripts/rebuild.ps1`; platform: `pwsh cli/scripts/test-all.ps1` + `pwsh cli/scripts/sync.ps1 --check`.
- [-] 1. Clean-machine install proof (owner picks Windows Sandbox/VM) — done when: a dated transcript of tia/scripts/clean-machine-test.ps1 shows B1, B2, D14 pass for the shipped zip
      dropped: parked 2026-12-06: remote session, no reboot; reopen when owner is at the machine
- [x] 2. solid: `help --json` + `help <verb> --schema` + field-bench on a real .SLDASM/.SLDDRW — done when: every write verb's skeleton passes `--check`, and the bench shows 100% of verbs run with every envelope <= 9.5 KB and 0 orphan SLDWORKS.exe
      evidence: solid help --json 7.7KB; help VERB --schema: 49/49 write skeletons pass batch --check; field-bench 92/92, max 2656B, SLDWORKS 1->1 on proj/Asm1.SLDASM (612f19c, 61e3b79)
- [ ] 3. solid: `rules-check` (dangling dims, missing mates, unresolved refs) + headless PNG `preview` — done when: a seeded-defect fixture is flagged with exact object ids
- [ ] 4. tia: licensed path live on a clean profile (trial grant, first-run activation, Worker ledger) — done when: a dated transcript shows the serial bound and `tia licenses` green
- [x] 5. tia: `rules-check` verb over docs/BOAS-PRATICAS.md R1-R9 — done when: a block breaking R3 or R5 returns rule id + block name
      evidence: tia rules-check over R1-R9 verified passing in src/Tia.Core/RulesCheck.cs + 4 suites in Program.RulesAndIoManifest.cs (rebuild.ps1 4141 ok, 0 fail, commit 15d8fba)
- [x] 6. revit: `rvt doctor` (manifest path, slot dll hash, security prompt, startup log) — done when: each failure seen on 2026-12-06 (no log, prompt unanswered, IPC down) yields a distinct `next`
      evidence: revit doctor Ring-0 diagnostic verified in revit 0.7.0 (src/Rvt.Core/Doctor.cs: manifest, slot DLL hashes, security prompt, startup log, actionable next)
- [ ] 7. codesys: second OEM profile (Machine Expert or WAGO) passes `tree`, `compile`, `export-plcopen` — done when: a dated run on that profile
- [ ] 8. kicad (`kia`): `help --schema`, telemetry/friction/review loop, `feedback` through CliKit — done when: `kia help <verb> --schema` < 2 KB for each declarative verb and a redaction test passes
- [ ] 9. Blind replay v2 per CLI on a cheap model (src/ and .handoff/ forbidden) — done when: every friction costing >= 2 calls is an A<N> row with a status
