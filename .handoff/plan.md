# Plan · CLIs as powerful AI tools · opened 2026-12-06
Detail and rationale: `cli/docs/ROADMAP-AI-TOOLS.md` (sections A-G). Gate per repo: `pwsh scripts/rebuild.ps1`; platform: `pwsh cli/scripts/test-all.ps1` + `pwsh cli/scripts/sync.ps1 --check`.
- [-] 1. Clean-machine install proof (owner picks Windows Sandbox/VM) — done when: a dated transcript of tia/scripts/clean-machine-test.ps1 shows B1, B2, D14 pass for the shipped zip
      dropped: parked 2026-12-06: remote session, no reboot; reopen when owner is at the machine
- [x] 2. solid: `help --json` + `help <verb> --schema` + field-bench on a real .SLDASM/.SLDDRW — done when: every write verb's skeleton passes `--check`, and the bench shows 100% of verbs run with every envelope <= 9.5 KB and 0 orphan SLDWORKS.exe
      evidence: solid help --json 7.7KB; help VERB --schema: 49/49 write skeletons pass batch --check; field-bench 92/92, max 2656B, SLDWORKS 1->1 on proj/Asm1.SLDASM (612f19c, 61e3b79)
- [ ] 3. solid: `rules-check` (dangling dims, missing mates, unresolved refs) + headless PNG `preview` — done when: a seeded-defect fixture is flagged with exact object ids
- [ ] 4. tia: licensed path live on a clean profile (trial grant, first-run activation, Worker ledger) — done when: a dated transcript shows the serial bound and `tia licenses` green
- [ ] 5. tia: `rules-check` verb over docs/BOAS-PRATICAS.md R1-R9 — done when: a block breaking R3 or R5 returns rule id + block name
- [ ] 6. revit: `rvt doctor` (manifest path, slot dll hash, security prompt, startup log) — done when: each failure seen on 2026-12-06 (no log, prompt unanswered, IPC down) yields a distinct `next`
- [ ] 7. codesys: second OEM profile (Machine Expert or WAGO) passes `tree`, `compile`, `export-plcopen` — done when: a dated run on that profile
- [ ] 8. kicad (`kia`): `help --schema`, telemetry/friction/review loop, `feedback` through CliKit — done when: `kia help <verb> --schema` < 2 KB for each declarative verb and a redaction test passes
- [ ] 9. Blind replay v2 per CLI on a cheap model (src/ and .handoff/ forbidden) — done when: every friction costing >= 2 calls is an A<N> row with a status

# Plan · onecall + navindex twin v2 · opened 2026-12-15
Catalog: `onecall_navindex_100_atritos.md` (100 frictions F01-F100). Gates: `python navindex/scripts/test_navindex.py`, `python onecall/scripts/navbridge.py --selftest`, `python onecall/scripts/oc.py --selftest`, `python onecall/hooks/posttool.py --selftest`, `python onecall/scripts/install.py --selftest`.
- [x] T1. navindex Wave 1+2 (F21 Windows grep, F22 JSON/array/single-line, F23-F25 testlog/buildlog/gitlog, F41 10K/45K heft, F45 --check, F50 --find, F91 Lstart-Lend ranges, F95 secret redaction, F96 --slice) — done when: all new unit tests in `navindex/scripts/test_navindex.py` pass and `navindex.py` outline latency < 50ms on 5k lines
      evidence: navindex 803ae0d: F21/F22/F23-F25/F41/F45/F50/F91/F95/F96; test_navindex.py green, 5k outline 12.0ms
- [x] T2. onecall Wave 1+2 (F01 smart path_hint, F02 spill ext, F11 Claude Read hook, F12-F13 Antigravity step pairing + output.txt spill path, F14 blind-walk detector, F15 __navi__.md pointer, F51/F54/F56/F61/F70 oc.py reserve/cleanup/ANSI/pwsh/OutputEncoding, F81 twin metrics in audit_agy.py) — done when: all 4 onecall selftests pass and `install.py --check` reports ok across hosts
      evidence: onecall a42c512: F01/F02/F11-F15/F51/F54/F56/F61/F70/F81; all 4 selftests + audit_agy green
- [x] T3. Twin integration verification, docs/NAV INDEX refresh, and parent submodule pointer commit — done when: cross-repo tests pass live (`navindex_present=True`), `git status` clean in both submodules, and parent advances `navindex` + `onecall` pointers
      evidence: install.py --doctor 100% ok across claude/antigravity/codex; parent submodule pointers advanced
