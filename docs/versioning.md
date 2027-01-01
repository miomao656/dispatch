# Versioning and compatibility

Dispatch follows [Semantic Versioning](https://semver.org/): `MAJOR.MINOR.PATCH`.

## Stable in 2.x

The following are public interfaces. Backward-incompatible changes require a new major version:

- CLI commands and their documented flags, exit-code contract and JSON/plain output modes.
- HTTP `/v1/*` endpoints, authentication headers and documented JSON field names/semantics.
- MCP tool names, argument names and the documented result shape.
- `.dispatch/build.json` schema 2 and the documented compatibility subset of `.dispatch.toml`.
- On-disk SQLite state: upgrading must preserve existing jobs, hosts and credentials through the built-in
  migrations. Downgrading a database after a newer release is not supported.
- Job state names and their meaning: `queued`, `pending_sync`, `ready`, `running`, `local`, `done`, `failed`,
  `cancelled`; host statuses `ready`, `draining` and the effective public `stale` state.

2.0.0 intentionally changed three MCP behaviors from 1.x: `validate` and `submit` default to `wait=false`,
`status` returns a compact summary without logs (use `logs`), and the unused `submit.repo` argument was removed.
The HTTP `/v1/*` and CLI contracts are unchanged; see [CHANGELOG.md](../CHANGELOG.md).

2.1.0 adds dual-era MCP `2026-07-28` support (legacy `initialize` remains), compact blocking summaries with
optional `wait_seconds`, `repo_path` in job metadata/filters, server-side `jobs` filtering/`limit`/`total_matching`,
additional job-summary hints, and MCP `isError` on failed calls. These are additive except that blocking MCP
responses no longer inline `logs`; use `logs(job_id, tail=...)`.

2.2.0 adds build-plan `env` and Docker `services` sidecars with readiness/health probes and aggregate
CPU/memory budgets. 2.3.0 adds service-aware placement, retry generations/preflight cleanup, public sidecar
observability, `ack_cancel`, and `--service` CLI flags. 2.4.x fixes sync/cache/placement issues, adds a
friendly dashboard with the Job log / events card at the top, `dispatch doctor`/`--version`, default Gradle
`.gradle-user` caching, and detached MCP follow-up execution: `wait=true` waits up to 25 s (MCP HTTP 30 s)
and then returns the job id to poll while sync/local work continues in `dispatch.follow`; `where=auto` with
`wait=true` is placed as `remote`. 2.4.1 adds the optional `deploy/Dockerfile.android-sdk37` worker image
recipe and refreshes the docs. 2.5.0 adds the build-plan `install` field (CLI `--install`, MCP tool schemas)
for root dependency-install commands baked once into a cached worker image via generated `docker build`;
install jobs require a Docker worker and are part of the result-cache identity.
2.6.0 adds failure diagnosis (`failure` blocks with kind/summary/hint/install), retry overrides (`--fix`,
`--install`), plan-aware `run`, `validate --cmd`, `explain` advice/preflight, `prepare`, `init`, `watch`/`logs
-f`, `dispatch images` worker inventories, `sync-agent`, `doctor --fix`, worker heartbeat inventory and
derived-image TTL/LRU pruning, plus a dashboard New job form, Retry with fix, deep links, notifications and
accessibility controls. Build plans accept `android_sdk` and `apt` presets (additive).
2.6.1 fixes dashboard lag (server-side job filtering/ordering/limit before public views and
failure diagnostics, grouped `/v1/status` counts, latest-100 dashboard refresh with unchanged-DOM skipping),
moves the New job card to the bottom while keeping Job log / events at the top, and excludes `.git` from
working-tree sync for large repositories.
2.7.0 adds optional repo-root `.dispatchignore` patterns for user-configurable sync/cache exclusions
(rsync, tar fallback, `tree_id`) and a faster elapsed-sort path that ranks metadata before fetching the
selected job logs (plus fast pre-checks in failure diagnosis). These are additive.
2.7.1 serializes host-local sync clients per job with a lock and a state re-check, preventing concurrent
`sync-agent` and inline `run`/`prepare`/`retry` rsyncs from colliding in one workspace.
2.7.2 syncs `.git` metadata by default again (opt out with `.git` in `.dispatchignore`) and materializes a
standalone git dir for linked worktrees, so git-aware validators work on workers; `.git` exclusion was a
2.6.1/2.7.0 sync optimization that broke such validators.

## Not part of the compatibility promise

- Internal Python modules/functions not exported by the CLI, HTTP API or MCP bridge.
- Exact log wording, dashboard styling and the ordering of unordered JSON object keys.
- Resource limits on the native backend (`image`, `cpus`, `memory_mb` are accepted but not enforced there).
- Deployment examples, default example hostnames, and third-party services.

## Deprecation

A deprecated stable interface gets a `Deprecation` note in `CHANGELOG.md` and docs for at least one minor
release before removal in a major release. Security fixes may require an immediate behavior change; such a
change is documented in `SECURITY.md` or the release notes.

## Releases

Release notes live in [CHANGELOG.md](../CHANGELOG.md). Patch releases are backward-compatible bug fixes,
minor releases add backward-compatible behavior, and major releases may change stable interfaces.

| Release | Highlights |
|---|---|
| 2.1.x | Modern/legacy MCP support, `wait_seconds`, `jobs`/`logs` tools, `repo_path` filters. |
| 2.2.0 | Build-plan `env`, Docker `services` sidecars, aggregate CPU/memory budgets. |
| 2.3.0 | Service-aware placement/health, retry generations, `ack_cancel`, `--service`, artifact retry safety. |
| 2.4.x | Coverage/tar sync fixes, Gradle cache default, LRU placement, friendlier dashboard, detached MCP wait helper, `doctor`/`--version`, optional Android API-37 image recipe. |
| 2.5.x | Build-plan `install` for root dependency installation baked into a cached worker image (`dispatch-deps:<hash>`). |
| 2.6.x | Failure hints/retry fixes, plan-aware run/preflight/prepare/init/watch/sync-agent, worker inventory/doctor checks, dashboard New job/notifications/a11y, derived-image TTL/LRU. |
| 2.7.0 | Optional `.dispatchignore` sync/cache exclusions; faster elapsed sort and failure diagnosis. |
| 2.7.1 | Per-job sync lock between `sync-agent` and inline run/prepare/retry clients. |
| 2.7.2 | Sync `.git` metadata by default; materialize standalone git dirs for linked worktrees. |
