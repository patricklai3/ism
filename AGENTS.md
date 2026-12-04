## Skill Routing & CLI Efficiency

Read the matching `SKILL.md` before starting non-trivial work:
- Frappe DocTypes, hooks, APIs, bench, or DB queries: `d:\ism\.agents\skills\frappe-app-dev\SKILL.md`
- Code, PR, or diff review: `d:\ism\.agents\skills\frappe-code-review\SKILL.md`

Prefer `agy-fast` (`batch_search`, `quick_outline`, `apply_edits`), `rg`, and `git` CLI commands over PowerShell `Get-ChildItem | Select-String` so batching and `rtk` compression apply.

## Parallel Worktrees & Frappe Testing

- Never run `promote-to-main.ps1`, mutating `provision-bench-slots.ps1`, or raw `ssh` / `wsl` / `docker exec` commands targeting `staging-bench`, `prod-bench`, `staging.localhost`, `prod.localhost`, `frappe-bench`, or `development.localhost` from a worktree or non-`main` branch (enforced by `.agents/scripts/enforce_bench_isolation.py` via `PreToolUse`).
- Run isolated migrations, tests, scripts, and previews from any worktree on `ism-lightspeed-srv` over pure-Git SSH with:
  `powershell -ExecutionPolicy Bypass -File scripts\test-in-slot.ps1 -Module <mod1,mod2>`
  (`slot-1`..`slot-5` by default; `wt1..wt5.localhost`, ports `8001`–`8005` forwarded locally on `-Serve start`, Redis `/1`–`/5`, leased via sticky/golden/LRU kernel `flock`, with automatic schema-fingerprint migration detection).
- Do NOT fire parallel `test-in-slot.ps1` calls from the same worktree, and run `test-in-slot.ps1` via native `run_command` (not `run_checks`); batch comma-separated `-Module` / `-Test` flags in one call (same-worktree auto-slot runs serialize by default to preserve warm DBs, and multi-module calls execute in a single Frappe process).
- Check slot lease status, golden generation freshness, and recent telemetry from any checkout with `powershell -ExecutionPolicy Bypass -File scripts\provision-bench-slots.ps1 -Status -History 10`.
- Only the coordinator on canonical `D:\ism` (`main`) runs `scripts\promote-to-main.ps1` after merging branches (pushes `main` + `ism-frappe` `staging` subtree to `ism-lightspeed-srv`, refreshes the remote golden snapshot using `golden_input_fp` + Tier-0 `base_upstream.sql.gz` caching, runs Stage B smoke tests, and warms idle stale slots in the background; pass `-DeployStaging` to roll out to `staging.localhost`, `-Fast` for quick trunk syncs, or `-SlotSync eager` for a full 5-slot reset).

## Minimal Scope & Reuse Discipline

Before writing new code, trace the callers, tests, fixtures, and DocType/config touchpoints your change reaches, then pick the first option that fully solves the task:

1. **Skip unrequested work** — no speculative abstractions, wrappers, flags, or "for later" config; deletion beats addition.
2. **Reuse existing `ism-frappe` / `ism-agent-os` code** — follow surrounding conventions and shared helpers.
3. **Use Frappe / ERPNext / stdlib / installed dependencies** — prefer built-in DocType/ORM/UI/ERPNext primitives over custom reimplementations; never add a dependency for a few lines.
4. **Write the shortest clear diff** that preserves repository structure and handles edge cases cleanly.

- **Never cut safety:** keep trust-boundary validation, permission checks, error handling preventing data loss, and anything explicitly requested.
- **Test non-trivial logic:** any new branch, loop, parser, pricing/money calculation, or permission/security logic ships with a focused unit test; bug fixes trace all callers and fix the root cause once.
- **Mark deliberate shortcuts:** comment known limits as `shortcut: <limit>, <when to upgrade>`.
- **Close with risks:** end implementation replies with a 1-line note of anything skipped/unverified or residual risk.
