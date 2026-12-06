# Plan · post-release improvement queue · opened 2026-12-05
Never release or deploy the site without asking.
- [x] 1. End-to-end perpetual activation: released zip against local `wrangler dev`, no production writes — done when: the client gets status=ok, a local D1 row exists, and a second machineId is refused
      evidence: 2026-12-06: v3.10.0 commercial zip (sha d3c8f0d4...5114) runtime/v21/tia.exe vs local Node server (real Worker code, .dev.vars ACTIVATION_KEY = embedded activation.pub, SQLite as D1): client status valid/activation=server, row in activations, 2nd machineId refused (also other board), no-lic refused. Local only, prod untouched; machine state restored.
- [x] 2. NAV INDEX pre-commit hook leaves a stale index after `git commit -- paths` — done when: a partial commit in a temp repo ends with a clean `git status`
      evidence: 2026-12-06 navindex 2b381a9: post-commit hook resyncs index after 'git commit -- paths' (was MM); test_navindex.check_partial_commit_resync passes; hooks reinstalled in cad/tia/solid/codesys; parent pointer a662c96
- [x] 3. `cli/scripts/sync.ps1 --apply` keeps NAV INDEX headers in twins — done when: apply followed by `git status` shows no header-only change in the five CLIs
      evidence: 2026-12-06 cli sync.ps1 --apply keeps twin NAV INDEX header (regex shared, prepended on write); test-all.ps1 asserts header kept + --check clean after apply; test-all ALL GATES PASSED exit 0; sync --check IN-SYNC in 5 CLIs
- [ ] 4. Close cad friction A13, A41, A42, A44, A51-A53 — done when: `pwsh scripts/friction.ps1 open` in cad lists none and rebuild exits 0
- [x] 5. License test gaps: revit harness, R3 and R4 — done when: `rebuild.ps1` runs them and a reverted fix fails
      evidence: 2026-12-06 revit 2433574: cad license suite ported (6 cases pass under rebuild.ps1; clock walk-back mutation fails license.PerpetualAndClockRollback). R4: solid c85e8ee + tia c514398 PostRefusal tests, reverting the fix fails both. R3 stays untestable (DPAPI failure cannot be forced), recorded in COMMERCIAL-LICENSE-DIFF.md
- [x] 6. Offline CI for cli, cad, revit, solid — done when: a workflow run is green in each, or a doc states why a repo cannot run hosted
      evidence: 2026-12-06 hosted CI green: cad run 47656806746, revit 47656945567, solid 47657205551, cli 47657591363 (windows-latest, offline build/tests/docs checks; cli runs test-all.ps1). Env-dependent tests fixed: solid arityHresult skips without SOLIDWORKS interop, cli username scrub skipped on GITHUB_ACTIONS, cli telemetry order test uses local offset
- [ ] 7. New license rules against a real activated commercial install (never exercised) — done when: a commercial build activated by the previous version still reports licensed under the new one
- [ ] 8. Site: submit checkout and contact form in a real browser after the nonce CSP — done when: no CSP violation in the console (submitting needs user OK)
