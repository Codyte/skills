# Handoff · START CLI portfolio · 2026-12-06 (post-release queue, 2)

## Goal
Continuous improvement of the START CLIs and site. Reply in Portuguese. Autonomy granted by the
user (2026-12-06): proceed as an engineer; ask-list in `~/.claude/CLAUDE.md` still applies.

## State
- HEAD: `548b22b` (parent). Children: cad `301b530`, revit `ebb1387`, solid `45f3e99`, cli `0850a2d`
  (cli is gitignored in the parent: no pointer), tia `c514398`, navindex `2b381a9`, handoff `cb3ca97`.
- Queue (`.handoff/plan.md`): steps 1, 2, 3, 5, 6 ticked with evidence. Open: 4, 7, 8.
- Session setup done: `~/.claude/session-inject.json` injects `~/.claude/operating-card.md` and the
  full `onecall/SKILL.md` (about 3k tokens) at every start. Not measured yet.
- Local tia activation state was backed up and restored after the step-1 test. Test machine still has
  its old trial receipt (ActMachine D7FC920C624471D2).

## Decisions (and why)
- Step 1 used a Node server with the real Worker code, `.dev.vars` and SQLite as D1, not `wrangler dev`
  (not installed; the site tests use the same shim). Script was temporary (scratchpad).
- navindex 2b381a9: partial commit `git commit -- path` left `MM` because the pre-commit `git add` only
  reaches the temp index; a post-commit hook resyncs. Hooks reinstalled in cad/tia/solid/codesys.
- Friction A41/A42/A44/A51/A53 closed with `--partial` (rule or code change, live unverified).
- Hosted CI added to cad, revit, solid, cli (windows-latest, offline). Fixed three environment-bound
  tests (solid arityHresult needs SOLIDWORKS interop; cli username scrub; cli telemetry order uses the
  local offset). tia and codesys already had CI.
- R3 (DPAPI failure swallowed) stays untested: it cannot be forced. Recorded in
  `cli/docs/COMMERCIAL-LICENSE-DIFF.md`.

## Next steps (ordered)
1. Step 4 remainder: A13 (cold-start acad never loads Cad.Plugin) and A52 (re-applying scene-apply on a
   layout with a viewport leaves vpNumber=2) need a live AutoCAD (Ring 1A, one caller at a time).
   Ask the user before opening AutoCAD sessions; otherwise leave open.
2. Step 7: new license rules on a previously activated commercial install. Needs an old release (tia
   v3.8.1 in `tia/workspace/dist`) plus a receipt it wrote; the server now refuses perpetual requests
   without `lic`, so build the receipt against a local server or an older server revision.
3. Step 8: site checkout and contact form under the nonce CSP. Submitting needs user OK. Loading the pages
   and reading the console is allowed.
4. After those: token-efficiency analysis the user asked to do "in the next sessions" (measure with
   `onecall/scripts/audit.py`; trim injection; decide on a Haiku worker agent).

## Briefing (step 1)
- Facts: `cad/docs/ATRITO-CLI.md` rows A13 and A52 are the only open friction (`pwsh scripts/friction.ps1 open`).
  `scripts/friction.ps1 close AN "Fixed: ... Verified: ..." --partial` appends "(live unverified)".
- Flow: scene-apply CLI (`cad/src/Cad.Cli/EditVerbs.cs`) sends params to the plugin
  (`cad/src/Cad.Plugin/PluginScene.cs`); `--prune-layouts` already wired.
- Works: `pwsh scripts/rebuild.ps1` in each repo is the only gate; `gh run watch <id> --exit-status` for CI.
- Traps: RTK `grep` mangles patterns (use python or /usr/bin/grep); the tool layer halves backslashes in
  Bash heredocs (build regexes with chr(92) or use the Edit tool); python on Windows needs `C:/` paths,
  not `/c/`; no attribution lines in commits.
- Unverified: A51/A53 live behavior; CI for tia and codesys not re-run this session.

## Key files
- `.handoff/plan.md` — queue with done-when conditions
- `cad/docs/ATRITO-CLI.md` — friction ledger; `cli/docs/COMMERCIAL-LICENSE-DIFF.md` — license rule diff
- `~/.claude/operating-card.md`, `~/.claude/session-inject.json` — session auto-injection

## First call
git -C C:/Users/Carlos_Ortiz/.agents/skills status -sb | head -5; cd cad; pwsh -NoProfile -File scripts/friction.ps1 open | cut -c1-90

## Open / blockers
- User decisions pending: create a Haiku worker agent in `~/.claude/agents`? (not created)
- Owner action: `C:\site\.dev.vars` holds `ACTIVATION_KEY` in clear.
- Parent repo has unrelated dirty files (.gitignore, kicad, onecall, synced/ deletions); do not touch.

## Skills
- cli
- onecall

## Effort
medium for step 4/7 — live or integration work. Raise if a live AutoCAD session is needed.
