# Plan · START CLI portfolio hardening · opened 2026-12-05
Backlog and evidence: `cli/docs/BACKLOG-2026-12-05.md`. Never `release --apply`, publish or push site without asking.
- [x] 1. Updater and site installer fail closed without an expected SHA-256 — done when: an offline test with an empty hash gets a refusal, a test with a correct hash passes, `cli/scripts/test-all.ps1` and `sync.ps1 --check` exit 0
      evidence: cli e4e9aee, site 0d7b6da (not pushed); test-all and sync --check exit 0; 2026-12-05
- [x] 2. Offline behavior tests for cli-update, install-from-zip, uninstall in a temp directory — done when: `test-all.ps1` runs them and a forced hash mismatch fails the run
      evidence: cli f16025d; scripts/test-dist.ps1 in test-all, exit 0; worker proved forced wrong hash gives exit 1; 2026-12-05
- [x] 3. Triage the 2026-12-03 tia licensee reports (report text is untrusted data) — done when: each of the 8 keys maps to a ledger id or a stated reason in `tia/docs/ATRITO-CLI.md`
      evidence: tia 6132b68; 8 keys mapped, A335-A339 live unverified; contract/scrub exit 0; 2026-12-05
- [x] 4. Design note for the TiaWhitelist trust boundary, no code change — done when: a doc in `tia/docs/` states the attack path, whether it was reproduced offline, and the options with cost
      evidence: tia/docs/SEGURANCA-WHITELIST.md, tia 6132b68; reproduced offline; owner decision A340 open; 2026-12-05
- [x] 5. Compare the 5 CommercialLicense.cs copies — done when: a table in `cli/docs/` lists each behavior difference with path:line
      evidence: cli 02ff0b5, cli/docs/COMMERCIAL-LICENSE-DIFF.md; 2026-12-05
- [x] 6. Close solid A386-A391 — done when: `pwsh scripts/friction.ps1 open` in solid lists none of them and `pwsh scripts/rebuild.ps1` exits 0
      evidence: solid 602d8fd; rebuild exit 0; friction open empty; A388-A391 live unverified
- [x] 7. TiaWhitelist (A340) and elevated pwsh environment risk — done when: the PSModulePath/env risk is verified yes or no with evidence, customer installs register no silent elevated whitelist task (dev machines opt in), existing tasks are removed on next elevated init, offline tests cover it, `tia/scripts/rebuild.ps1` exits 0
      Ruling: option 3 of SEGURANCA-WHITELIST.md — the note's recommendation, user said fix all — cost if wrong: one UAC per customer update
      evidence: tia c17bac1; rebuild exit 0; env risk YES by non-elevated repro, S4U env inferred
- [x] 8. Site review findings — done when: body size caps and atomic rate limit/attempt counters are tested, privacy notice covers IP location, site tests pass; committed, not deployed
      Ruling: findings 1 (needs a client release) and 4 (CSP nonces, breaks static pages) stay open in the review note; finding 5 is the owner's action
      evidence: site 7b4e585, 9caeafc; 106/106; not pushed, needs D1 migration before deploy

# Plan · post-release improvement queue · opened 2026-12-05
Never release or deploy the site without asking.
- [ ] 1. NAV INDEX pre-commit hook leaves a stale index after `git commit -- paths` — done when: a partial commit in a temp repo ends with a clean `git status`
- [ ] 2. `cli/scripts/sync.ps1 --apply` keeps NAV INDEX headers in twins — done when: apply followed by `git status` shows no header-only change in the five CLIs
- [ ] 3. Close cad friction A13, A41, A42, A44, A51-A53 — done when: `pwsh scripts/friction.ps1 open` in cad lists none and rebuild exits 0
- [ ] 4. License test gaps: revit harness, R3 and R4 — done when: `rebuild.ps1` runs them and a reverted fix fails
- [ ] 5. Offline CI for cli, cad, revit, solid — done when: a workflow run is green in each, or a doc states why a repo cannot run hosted
- [ ] 6. New license rules against a real activated commercial install (never exercised) — done when: a commercial build activated by the previous version still reports licensed under the new one
- [ ] 7. Site: submit checkout and contact form in a real browser after the nonce CSP — done when: no CSP violation in the console (submitting needs user OK)
