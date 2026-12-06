# Plan · solid foundation: trustworthy release chain · opened 2026-12-06
Source: cli/docs/BACKLOG-2026-12-05.md. Autonomy granted by the user; ask-list in ~/.claude/CLAUDE.md still applies.
- [ ] 1. Backlog #2: tia whitelist.ps1 trusts a user-writable runtime\v<N>\tia.exe while elevated — done when: the task verifies the exe (hash or signature) from a protected copy before running it, a test fails when the exe is swapped, and tia rebuild exits 0
- [ ] 2. Backlog #3: behavior tests for cli-update.ps1, install-from-zip.ps1, uninstall.ps1 (today only parse + ASCII) — done when: cli/scripts/test-all.ps1 runs them in a temp dir (bad hash refused, good zip installed, uninstall removes only its paths) and a reverted fix fails
- [ ] 3. Backlog #8: triage the 7 untriaged licensee reports in tia/workspace/feedback/ (2026-12-03) — done when: each file is cited by key in a ledger row (Fixed/Won't fix/Superseded) or in an answer
- [ ] 4. Backlog #4: package authenticity beyond a SHA-256 from the same channel — done when: a decision record (signature scheme, key custody) exists in cli/docs and the update path verifies it, or a Won't fix with the measured risk
- [ ] 5. Backlog #5: unify the 5 CommercialLicense.cs copies behind CliKit — done when: one source builds in all 5 CLIs, every license suite still passes, sync.ps1 --check clean
- [ ] 6. Backlog #9: live validation per CLI (clean-machine install, init.ps1 after update, one live IDE verb each) — done when: a dated evidence line per CLI
