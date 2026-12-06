# Plan · post-release improvement queue · opened 2026-12-05
Never release or deploy the site without asking.
- [ ] 1. End-to-end perpetual activation: released zip against local `wrangler dev`, no production writes — done when: the client gets status=ok, a local D1 row exists, and a second machineId is refused
- [ ] 2. NAV INDEX pre-commit hook leaves a stale index after `git commit -- paths` — done when: a partial commit in a temp repo ends with a clean `git status`
- [ ] 3. `cli/scripts/sync.ps1 --apply` keeps NAV INDEX headers in twins — done when: apply followed by `git status` shows no header-only change in the five CLIs
- [ ] 4. Close cad friction A13, A41, A42, A44, A51-A53 — done when: `pwsh scripts/friction.ps1 open` in cad lists none and rebuild exits 0
- [ ] 5. License test gaps: revit harness, R3 and R4 — done when: `rebuild.ps1` runs them and a reverted fix fails
- [ ] 6. Offline CI for cli, cad, revit, solid — done when: a workflow run is green in each, or a doc states why a repo cannot run hosted
- [ ] 7. New license rules against a real activated commercial install (never exercised) — done when: a commercial build activated by the previous version still reports licensed under the new one
- [ ] 8. Site: submit checkout and contact form in a real browser after the nonce CSP — done when: no CSP violation in the console (submitting needs user OK)
