# Harness interaction research — simpler agent and session usage

**2026-12-18 status (2.1.0):** the pre-2.0 findings below are historical. P0 items 1–4 were implemented
in 2.0.0; the remaining MCP/session friction was reassessed and implemented in 2.1.0 — dual-era MCP
`2026-07-28` support, compact blocking summaries, `wait_seconds`, server-side job filters, `repo_path`
identity, placement/cancellable/queued hints, MCP `isError` for failed calls, and dynamic `images()`/`hosts()`
guidance (no hard-coded image list). Still deferred: a `dispatch harness setup` command, full
single-source generation of skill/instruction text, explicit progress notifications, and a DSH tool-catalog
refresh helper. New regression coverage lives in `tests/test_mcp_ux.py`.

The original note from before 2.0:

This research note originally described the pre-2.0 MCP surface. **P0 items 1–4 and the dashboard
local-OS/favicon polish were implemented and released in 2.0.0**; the remaining P1/P2 items are future work.

## What exists today

- A stdio MCP bridge (`dispatch-mcp`) talks to the hub and is configured per harness.
- Before 2.0.0 the bridge advertised eight tools and `status` embedded logs. It now advertises ten tools
  (adding `jobs` and `logs`), `status` is compact, and `validate`/`submit` both default to asynchronous
  submission.
- `initialize` also sends a short server-instructions string.
- `bootstrap.sh client` installs the CLI/MCP wrappers and copies the `build-validation` skill when a DSH skills
  directory exists. Harness configuration (for example `mcp-dispatch` in the DSH overlay) is manual.
- DSH binds a tool catalog per session and caches the mounted MCP client's list. A new session or an overlay
  remount/app restart is needed to see changed tool schemas.

## Friction found in the current surface

| Area | Observation | Effect on an agent/session |
|---|---|---|
| Finding old work | MCP has `status(job_id)` but no `jobs`/`logs` tool; the CLI has `jobs` and `logs` | After context compaction or a session restart, a job id is lost and the agent cannot discover recent jobs from MCP |
| Polling defaults | `validate` defaults to `wait=false`; `submit` defaults to waiting; both appear in the same tool list | Agents can accidentally block a tool call on a long build, or miss that they must poll |
| Poll response size | `status` returns the full job payload including logs every time; there is no compact summary tool | Repeated polling is noisy and spends context before the job is finished |
| Schema drift | `submit` exposes a `repo` field that the bridge does not forward; `validate` reads `idempotency_key` in code but does not expose it in its input schema | Agents can pass a documented-looking field that has no effect, or cannot use deduplication consistently |
| First-call friction | `repo_path` is required, there is no "latest job" or session-scoped lookup | An agent must remember an absolute path and a job id across turns |
| Installation | MCP wiring is a manual edit in each harness; bootstrap only copies the skill to DSH when the directory already exists | New sessions require manual configuration and can miss the skill/instruction block |
| Guidance drift | The same guidance is repeated in MCP instructions, the skill, harness AGENTS blocks and docs; host availability notes can go stale | Agents see conflicting hints (for example, a skill saying no native macOS worker exists) |
| DSH caching | Adding/renaming tools is not visible to already-open sessions until the MCP client is remounted | Tool-surface changes need release notes and a simple way to refresh sessions |

## Recommended improvements

### P0 — make a session self-sufficient

1. **Add `jobs` and `logs` MCP tools** (CLI parity).
   - `jobs(limit=10, repo?, state?, host?)` returns compact newest-first summaries: id, repo, state, host, exit
     code, duration, error and cache flag.
   - `logs(job_id, tail?)` returns logs only when asked; keep `status` for state/timings/metadata.
   - This lets an agent recover after context loss or a harness restart without remembering a job id.
2. **Use one wait convention in MCP:** default `wait=false` for both `validate` and `submit`; make blocking
   explicit with `wait=true` (optionally `wait_seconds`). Keep `explain` non-submitting. Document the one
   convention in the tool descriptions, server instructions and skill.
3. **Return compact poll responses:** state/host/exit/error/timings plus a short `next` hint
   (`poll`, `wait`, `read_logs`) rather than embedding the full log on every `status` call.
4. **Fix schema/forwarding mismatches:** either forward `repo` explicitly or remove it; expose
   `idempotency_key` on `validate` if supported; cover both with MCP tests.

### P1 — make setup and guidance consistent

5. **Single canonical guidance source.** Generate or test the MCP instructions, skill and harness examples from
   one source. Include the three things agents most often need: the primary `validate` flow, when local
   fallback/cancellation applies, and native worker labels (macOS/Windows) without claiming which hosts are
   currently registered.
6. **A harness setup command.** Add `dispatch harness setup --harness dsh|pi|opencode` (or a
   `bootstrap.sh client` option) that prints/patches the correct entry with a backup, installs the skill where
   the harness looks, and verifies `initialize` + `tools/list`. For unsafe configs, print the exact snippet
   instead of editing silently.
7. **Install the skill for every supported harness**, not only a pre-existing DSH directory. Make the skill
   discoverable by new sessions and keep `docs/harness-integration.md` as the single wiring reference.
8. **Avoid stale deployment claims in instructions.** Guidance should describe capabilities and how to query
   `hosts`; it should not say a native host is or is not currently registered. Agents can call `hosts` at
   runtime.

### P2 — make async work resilient

9. **Explicit queued/local hints.** When a job is queued because no eligible worker is live, include why
   (no compatible worker, pinned host busy, where=remote) and whether `hosts` shows a stale worker. For local
   fallback, state clearly that the hub cannot cancel it.
10. **Session-friendly job metadata.** Consider a stable job label/idempotency key derived from the repo; persist
    a short "recent jobs for this repo" view (already possible via `jobs(repo=...)`). Avoid a new session id
    protocol unless a harness can supply one.
11. **Add `jobs`/`logs` first, then churn nothing.** Because DSH caches tool schemas per mounted client, add the
    new tools in one release, announce the refresh step, and avoid renaming existing tools. Keep MCP text-JSON
    payloads backward-compatible for harnesses that parse them as text.

## Suggested order and verification

1. Add `jobs`/`logs` + compact `status` + consistent wait defaults + schema fixes, with MCP/CLI tests.
2. Rewrite the server instructions and `build-validation` skill from one checklist; test that the installed
   skill matches the repo copy.
3. Add harness setup command and verify fresh sessions for DSH, pi and opencode.
4. Update `docs/harness-integration.md` and release notes, including the DSH remount/new-session requirement.

The main principle: **an agent should be able to discover recent work, submit the right job, and poll it with
small, predictable responses — without remembering a job id or guessing which of two wait defaults applies.**
