# Handoff · START CLI portfolio · 2026-12-06 (foundation: trustworthy release chain)

## Goal
Make the CLIs a solid, trustworthy base (user: "preparar uma base realmente solida e confiavel"). Reply in Portuguese. Autonomy granted: decide, do not ask; ask-list in ~/.claude/CLAUDE.md still applies.

## State
- HEAD: `d1da00a` (parent). Children: cad `a708a23`, tia `1d4da5a`, onecall `9d8ce4e`, solid `45f3e99`, revit `ebb1387`, cli `0850a2d` (cli/cad ignored by parent: no pointer). Nothing pushed (parent ahead 5).
- Live state: none. Test servers stopped; tia local state (HKCU Software\tia-cli, %LOCALAPPDATA%\tia-cli) restored. Browser pane open on start-automacao.com. A pending Mercado Pago order exists for teste-csp@example.com (unpaid).
- Done this session: old plan fully closed (steps 1-8). A13 Fixed (Drawing Recovery window blocks autoload; plugin-status blockedBy; cad scripts/cold-start-loop.ps1), A52 Won't fix. New tools: onecall PreToolUse gate (`posttool.py --pre`, registered in ~/.claude/settings.json), tia scripts/activation-compat.ps1 (+activation-server.mjs). Haiku subagent test: gate blocked the 3rd isolated call, agent batched the rest.
- In progress: nothing. New plan opened (.handoff/plan.md, 6 steps).

## Decisions (and why)
- No new Haiku worker: cavecrew-investigator/reviewer already run on haiku (read-only); `worker` stays sonnet for integration work.
- Injection (~3k tokens, 2% of context) not trimmed: the lever is batching (audit: 14% batched, p50 context 134k).
- Backlog #1 is STALE: cli-update.ps1 already fails closed without an expected SHA (cli e4e9aee, lines 435-443) and the site installer refuses without a hash (C:\site\src\install.mjs:181). `--file` path hashes the file itself by design (trusted local zip). Do not redo it.
- Gate counts "isolated" calls by token independence (`depends`), not output size; a tiny output used to count as dependent and hid the gate.

## Next steps (ordered)
1. Plan step 1 (backlog #2, tia whitelist): read tia/scripts/whitelist.ps1, confirm the trust gap, fix, add a swap test.
2. Plan step 2 (#3 behavior tests), then 3 (#8 feedback triage), 4 (#4), 5 (#5), 6 (#9).
3. At session end re-run `python onecall/scripts/audit.py --since 2026-12-06` and compare with: batched 109 / single 669 (14%), p50 context 134k.

## Briefing (step 1)
- Facts: backlog row #2 says whitelist.ps1 runs elevated from a protected copy but trusts runtime\v<N>\tia.exe and tia.build.json from the user-writable checkout; a same-user process can replace both and trigger the TiaWhitelist task (cli/docs/BACKLOG-2026-12-05.md row 2, line truncated in my read: read the full row).
- Flow: unverified; trace whitelist.ps1 callers (init.ps1 registers the task) before editing.
- Works: gate for every repo is `pwsh scripts/rebuild.ps1` (tia: also its own test script); `pwsh scripts/friction.ps1 open` lists open friction; `python handoff/load_handoff.py --tick N "evidence"` closes plan steps.
- Traps: RTK `grep` mangles patterns (use /usr/bin/grep or python); Git Bash mangles `/y` `/f` for reg.exe (use PowerShell tool); `cad init` from the cad shim fails with a locked shim exe (run `pwsh scripts/init.ps1` directly); PowerShell here-strings to python replace turn `\n` literal (use the Edit tool); python on Windows needs C:/ paths; no attribution lines in commits; tool layer halves backslashes in Bash heredocs.
- Unverified: whether the PreToolUse gate fires in future sessions after settings reload (it fired for a Haiku subagent in this one); CI for tia/codesys not re-run; live Drawing Recovery dialog on the fixed plugin-status.

## Key files
- `.handoff/plan.md` — the 6-step plan with done-when conditions
- `cli/docs/BACKLOG-2026-12-05.md` — ranked backlog (rows 2-9 still open)
- `tia/scripts/whitelist.ps1`, `tia/scripts/init.ps1` — step 1; `tia/scripts/__navi__.md`
- `cli/scripts/test-all.ps1` — step 2 harness; `cli/dist/scripts/{cli-update,install-from-zip,uninstall}.ps1`
- `onecall/hooks/posttool.py` — the gate; `cad/scripts/cold-start-loop.ps1`; `tia/scripts/activation-compat.ps1`

## First call
cd C:/Users/Carlos_Ortiz/.agents/skills; echo "=== 1 ==="; git status -sb | head -3 | cut -c1-90; echo "=== 2 ==="; /usr/bin/grep -n "^| 2 " cli/docs/BACKLOG-2026-12-05.md | cut -c1-900; echo "=== 3 ==="; wc -l tia/scripts/whitelist.ps1; /usr/bin/grep -nE "Register-ScheduledTask|tia\.exe|tia\.build\.json|Get-FileHash|Copy-Item" tia/scripts/whitelist.ps1 | head -20 | cut -c1-160

## Open / blockers
- User decisions pending: backlog #11 (employee-name labels in a public cad demo video), #12 (dirty parent repo), commercial direction.
- Owner action: C:\site\.dev.vars holds ACTIVATION_KEY in clear.

## Skills
- cli
- onecall

## Effort
medium for step 1 — security change in an elevated path plus a test. Raise if the fix needs a signing scheme (then it merges with step 4).
