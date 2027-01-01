# Changelog

All notable user-visible changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and releases use
[Semantic Versioning](https://semver.org/).

## [2.7.2] — 2027-01-01

### Fixed

- Working-tree sync includes `.git` metadata by default again. Excluding `.git` globally broke git-aware
  validation steps on workers (for example Ptaide's `generate_native_merge_manifests.py` running
  `git ls-files`, `git ls-tree`, `git show` and `git log`); repos that do not need Git on workers can opt out
  with `.git` in `.dispatchignore`.
- Linked Git worktrees now sync correctly: the client materializes a standalone temporary git dir from the
  common object/ref store plus the worktree's own HEAD/index, then sends it to `workspace/.git` (rsync and tar
  fallback), so the worker checkout is a real Git repository with the worktree's commit and tracked files.
- Docs updated for 2.7.2 (93 use cases).

## [2.7.1] — 2027-01-01

### Fixed

- Concurrent syncers on one host (`dispatch sync-agent` plus inline `dispatch run` / `prepare` / `retry`)
  now serialize per job with a host-local lock and re-check the job state under that lock before syncing.
  This prevents two rsyncs from writing to the same workspace (receiver `mkstemp`/rename
  `No such file or directory` errors) and avoids duplicate `ready` attempts after another client finished.

### Changed

- Docs updated for 2.7.1 (93 use cases).

## [2.7.0] — 2027-01-01

### Added

- Repo-root `.dispatchignore` for user-configurable sync exclusions: one pattern per line, `#` comments,
  blank lines ignored, optional leading/trailing slashes. Patterns without `/` match a file or directory
  name at any depth (for example `.tool-debug/`, `*.log`); patterns containing `/` match from the repo root
  (for example `docs/generated` or `/root.tmp`). Exclusions apply consistently to rsync, the tar fallback,
  and `tree_id` caching, so changing an excluded path does not invalidate cached results.

### Changed

- Elapsed-sorted job lists rank lightweight metadata rows first and fetch selected logs only for the final
  slice; failure diagnosis uses fast lowercase pre-checks before the missing-image/OOM regexes, reducing
  log-scanning cost for large failed jobs.
- Docs updated for 2.7.0 (93 use cases).

## [2.6.1] — 2026-12-31

### Fixed

- Dashboard lag: `/v1/jobs` now applies repo/repo_path/state/host/since filters, created ordering and
  `limit` in SQLite before building public job views and failure diagnostics, and returns `total_matching`
  for the filtered set. `/v1/status` uses a grouped state count instead of loading every job row/log, and
  job-list queries only load stored logs for failed rows (the only state whose diagnosis reads logs).
- Dashboard refresh fetches `/v1/status`, `/v1/hosts` and the latest 100 jobs in parallel, reports how many
  jobs are loaded out of the total, skips rewriting unchanged job/host tables, and places the **New job**
  card at the bottom of the page while keeping **Job log / events** at the top.

### Changed

- Working-tree sync now excludes `.git` metadata (rsync exclusions and tar fallback), avoiding gigabyte
  history transfers on large checkouts while still syncing source, untracked files and `.gitignore`.
- Docs updated for 2.6.1 (93 use cases).

## [2.6.0] — 2026-12-31

### Added

- Failure diagnosis: failed/cancelled jobs expose a `failure` block (`kind`, `summary`, `hint`, and optional
  suggested `install` commands for known gaps such as a missing Android SDK platform) in the API, `dispatch
  status`, MCP `status`/`logs`, and the dashboard log panel. `dispatch retry <id> --fix` / `--install CMD` and
  MCP `retry(fix=true, install=[...])` append fix commands and requeue; CLI retry syncs local checkouts.
- Plan-aware operations: `dispatch run` inherits the build plan and only overrides flags you pass;
  `dispatch validate --cmd ...` overrides the command; `dispatch explain` adds `advice` (e.g. compileSdk
  requirement not covered by the image) and worker `preflight` (eligibility, Docker/`install` support,
  base image presence, computed `dispatch-deps:<hash>` and cache status); `dispatch prepare --repo` prewarms
  derived dependency images; `dispatch init --repo` scaffolds a plan (Gradle compileSdk → image + `android_sdk`
  preset); `android_sdk` and `apt` plan presets compile to the same install commands.
- Worker visibility and lifecycle: heartbeat inventory carries agent version, features, disk/cache headroom
  and Docker images (size, creation age, derived flag, last used); `dispatch hosts`/`images` expose it;
  `dispatch doctor` flags outdated workers/missing `install` support plus stale MCP bridges with their parent
  process and `--fix` terminates stale bridges; install jobs only lease to workers advertising `install`;
  derived images are TTL/LRU-pruned on idle (`--deps-ttl-days`, `--deps-max`).
- CLI: `dispatch watch <id>` and `dispatch logs -f` stream logs/state with failure hints; `dispatch sync-agent`
  syncs `pending_sync` jobs from local checkouts (optionally `--root DIR`) so dashboard/retry jobs run;
  `dispatch images --host` shows per-worker inventories.
- Dashboard: **New job** form with template loading and live eligibility/image/install preview, **Retry with
  fix**, failure hints in the log panel (the job log stays visible and refreshable), deep-linkable
  `/#job/<id>` URLs, browser notifications + title badge, high-contrast toggle, keyboard shortcuts, keyboard
  focus styles, non-colour status cues, screen-reader state announcements, larger touch targets and clearer
  empty states; host cards show agent/features/disk/cache/derived-image inventory and warnings.
- Optional hub completion webhook (`--webhook-url` / `DISPATCH_WEBHOOK_URL`) POSTing job metadata (no env/logs)
  and dashboard/browser notifications for terminal transitions.

### Changed

- Docs/use cases updated for 2.6.0 (93 use cases). Derived dependency images are now auto-pruned on idle
  rather than never pruned. Dashboard job log / events stays at the top of the page.

## [2.5.0] — 2026-12-31

### Added

- Build-plan `install` (JSON schema 2 and flat `.dispatch.toml`, CLI `--install`, MCP `submit` / `validate` /
  `explain`): shell commands run once as root during a generated `docker build` derived from `image`; the
  result is cached on the worker as `dispatch-deps:<hash>` (keyed by the base image ID, commands, and plan
  env) and the job then runs as the normal unprivileged uid in that derived image. Missing system/SDK
  dependencies can be declared in the plan (for example `sdkmanager --install 'platforms;android-37.1'` or
  `apt-get install -y …`) instead of failing on a root-owned read-only toolchain directory or requiring a
  hand-rebuilt image. `install` jobs require a Docker worker (auto placement queues; `where=local` is
  rejected), are part of the result-cache identity, and are rejected by native/local execution. `setup`
  remains per-job non-root shell steps.

### Changed

- Documentation, version and use-case contract updated for 2.5.0 (92 use cases); Android API-37 guidance
  documents using `install` for extra SDK packages such as `platforms;android-37.1`.

## [2.4.1] — 2026-12-27

### Added

- Optional Android API-37 worker image recipe in `deploy/Dockerfile.android-sdk37`: builds
  `dispatch-android-sdk:37` from `ghcr.io/cirruslabs/android-sdk:36` with `platforms;android-37.0`,
  `build-tools;36.0.0`, `platform-tools`, and `ANDROID_PLATFORM_VERSION=37`. Documented build/load steps and a
  cached Gradle build-plan example; no per-job SDK copy is needed with the baked image.

### Changed

- Documentation refresh for 2.4.x: cleaner README with quick start, everyday-command table, placement/caching
  summaries, Gradle/Android guidance, troubleshooting and docs index; updated ONBOARDING, deploy guide,
  harness integration, agent skill, security, contributing and versioning docs with current versions, tool
  list, `dispatch doctor`/`--version`, detached MCP follow-up, dashboard behavior and the API-37 image.
- Docs and image-recipe consistency are covered by repo-asset tests.

## [2.4.0] — 2026-12-27

### Fixed

- Sync and tree identity no longer drop nested source packages named `coverage`; only root-level coverage
  output is excluded (the previous rules excluded every directory with that name, including Kotlin/Java
  feature packages). Source files survive both rsync and tar fallback syncs (the tar fallback now uses an
  explicit member list, fixing BSD tar's recursive exclusion semantics), and the tree hash includes ignored
  untracked source that is synced. Root-level coverage output is excluded only when it contains no tracked
  source; tracked root coverage is synced and hashed.
- MCP `submit`/`validate` blocking waits use a 25-second budget, continue sync/local work in a detached
  `dispatch.follow` helper process that survives the bridge, and return the submitted job id to poll when
  the budget expires; MCP HTTP requests time out at 30 seconds. `wait=true` with `where=auto` is placed as
  remote so a bounded wait does not start an implicit local build; explicit `where=local` runs in the
  detached helper.

### Added

- Auto-detected Gradle jobs mount a persistent `.gradle-user` cache with a workdir-relative
  `GRADLE_USER_HOME` (`.gradle-user`, or `../` back to the workspace root when `workdir` is set), so the same
  default works for Docker, native workers, and local fallbacks and reuses Gradle wrapper/dependency
  downloads across jobs.
- Least-recently-used worker tie-breaking in placement, so equally loaded workers rotate instead of always
  sending sequential/burst auto jobs to the alphabetically first host; submit placement is serialized so
  concurrent submissions cannot reuse one stale placement snapshot, and queued assignment now uses the same
  global planner across eligible workers on heartbeat.
- A friendlier responsive dashboard: connection health, masked token input, summary filter cards, search,
  auto-refresh toggle, host load, copyable job ids and logs, clear empty/error states, and accessible status
  controls. The Job log / events card is now at the top of the dashboard.
- `dispatch doctor` checks local/hub version agreement and flags stale long-lived `dispatch-mcp` bridge
  processes; `dispatch --version` and `dispatch-mcp --version` report the installed version.
- Dependency-free Node DOM-harness coverage for dashboard filters/search, safe job rendering, and log-request
  race protection, wired into CI when Node is available.

## [2.3.0] — 2026-12-23

### Added

- Docker-aware host backends and service-aware placement: sidecar jobs are rejected for
  `where=local`, wait for an eligible Docker worker instead of using native/local fallback,
  and expose the backend through heartbeats and public host metadata.
- Post-readiness sidecar health monitoring with deterministic probe seams, two-failure
  detection, main-container termination, exit 125, and best-effort lifecycle reporting.
- Retry generations and preflight removal of stale labelled Docker containers/networks;
  failed preflight cleanup blocks the new attempt with exit 125.
- Aggregate CPU/memory budgets shared by the main container and sidecars, including exact
  memory remainder assignment and server-side minimum-budget validation.
- Cache identity for canonical caches, CPU, and memory settings in addition to env/services.
- MCP `ack_cancel(job_id)` recovery, CLI repeatable `--service JSON`, and public sidecar
  metadata/state reporting with redacted environment keys and a services gauge.
- Retry artifact cleanup at the next successful lease, preventing stale tarballs from
  leaking or deleting a new attempt's upload.
- Agent protocol capability negotiation (`protocol=2`), legacy retry placement guards, and
  heartbeat-backed running-job cleanup guards.
- Generation validation for local fallback results and artifacts, including legacy generation-1
  compatibility and public generation metadata.
- Serialized attempt log/state/finish mutations and per-execution output-buffer locking.

### Fixed

- Retry leases carry generation and preserve env/services; requeues reset service state and
  defer stale artifact deletion until the replacement attempt is leased.
- Attempt endpoints validate generation with compare-and-set updates, public probe details and
  environment-bearing ready commands are redacted, and legacy hosts require explicit Docker advertisement.
- Unhealthy/failed sidecar states survive cleanup, and artifact cleanup failure blocks the retry lease
  with a clear error instead of silently starting with stale output.
- Host backend migration now uses an atomic `DEFAULT 'native'` ALTER, while new hosts still default to
  `docker`; protocol and running-job metadata have additive migrations.
- Artifact uploads are staged and published only after CAS succeeds, retention rechecks attempt identity,
  and local/remote stale updates cannot overwrite newer attempts.
- Validation rejects non-finite/overflowing generations and malformed service states without raising;
  terminal service failures are merged without being revived by non-terminal reports.
- Readiness and health probe output is redacted from public logs and service status; duplicate active
  generations are refused visibly instead of being silently ignored.
- Sidecar hardening now explicitly documents the image-default user/capabilities exception,
  while main containers retain the existing isolation controls.

## [2.2.0] — 2026-12-23

### Added

- Build plans and job submissions support validated `env` mappings and Docker `services` sidecars.
- Per-job Docker networks, DNS aliases, bounded readiness probes, cancellation, and orphan cleanup
  for sidecar containers and networks. Env/services participate in cache identity and leases, while
  public job output remains redacted.
- CLI `--env KEY=VALUE` forwarding and MCP `env`/`services` fields.

### Fixed

- Cancel/retry now waits for the old worker to acknowledge stop before reusing a job id.
- Readiness argv is literal for lists, service setup shares the job deadline, and sidecars have
  hardening/resource limits without forcing a user or capability drop.
- Explain output redacts env values, and Docker commands pass values through subprocess environments
  rather than argv. Container sweeps retain only explicitly tracked active sidecars.
- Retry is strict and atomic: cancelled jobs require acknowledgement, legacy hosted cancellations migrate
  as unacknowledged, and state/ack races cannot clobber a newer row. Failed cleanup is retried before the
  worker releases the job; Docker deadlines and native pre-start cancellation are enforced consistently.
- Added authenticated admin cancel acknowledgement for known-dead workers, main-container cleanup tracking,
  spawn-boundary cancellation checks, and retry artifact preservation. Housekeeping cannot release an active
  execution; only an exited job with confirmed cleanup is released.
- Serialized housekeep cleanup retries with new starts, restricted admin acknowledgement to stale/missing
  workers unless already acknowledged, and required custom Docker runners to support cancellation.

## [2.1.1] — 2026-12-18

### Fixed

- Modern `2026-07-28` `tools/list`, `resources/list`, `resources/templates/list` and
  `prompts/list` results include the required `ttlMs` (0 = no cache) and `cacheScope: "private"`
  fields. DSH's MCP client rejected the previous results with `Invalid result for tools/list:
  ttlMs ... cacheScope ...`, leaving the dispatch MCP tools unavailable over stdio.
- Added a regression test for modern cacheable result fields; `tools/call` remains non-cacheable.

## [2.1.0] — 2026-12-18

### Added

- Dual-era MCP stdio support: modern `2026-07-28` (`server/discover`, stateless per-request `_meta`,
  `resultType`, `serverInfo`) alongside legacy `initialize` versions through `2025-06-18`.
- `wait_seconds` on MCP `validate`/`submit` for bounded blocking; blocking calls return only a compact summary
  and never inline logs.
- `repo_path` on jobs (with additive SQLite migration), server-side `jobs` filters for
  `repo`/`repo_path`/`state`/`host`/`since` and `limit`, plus `total_matching`.
- Job summaries expose `placement`, `terminal`, `cancellable`, `repo_path`, queued/pending-sync reason and
  `next` hints. Failed MCP tool results now set `isError: true`.

### Changed

- MCP `validate`/`submit` blocking results are compact summaries; read logs through `logs(job_id, tail=...)`.
- Server instructions no longer hard-code the image list; call `images()`/`hosts()` for current values.

## [2.0.2] — 2026-12-18

### Fixed

- The tar fallback used when syncing a workspace from macOS now sets `COPYFILE_DISABLE=1`, preventing extended
  attributes from becoming AppleDouble `._*` files on Linux workers (which could pollute test fixtures and counts).

## [2.0.1] — 2026-12-18

### Fixed

- **Dashboard Hosts table shows local/remote scope and OS type** (derived from the SSH target and worker
  labels); the job host column now labels remote workers as `remote (Linux)`-style and local fallback as
  `local (macOS)`-style; cache hits show `cache`.
- The scope/OS fields are additive public host fields (`scope`, `os`) and do not change the HTTP API
  contracts. `local` scope means the worker's SSH target is loopback or the hub's own hostname.

## [2.0.0] — 2026-12-18

### Added

- MCP `jobs(limit, repo, state, host)` for newest-first compact job discovery, and `logs(job_id, tail)` for
  on-demand output with truncation reporting. Both have CLI/API parity and make sessions recoverable after
  context loss or a harness restart.
- Dashboard local jobs show the requesting platform as `local (macOS)`, `local (Linux)` or `local (Windows)`;
  `client_platform` is runner-supplied, normalized by the server, stored with the job and exposed publicly.
  Older jobs without metadata show `local (unknown)`.
- Project logo served at `/favicon.svg` and linked from the dashboard (`dispatch/web/favicon.svg` is packaged
  with `web/*.svg`).
- `validate` MCP schema now exposes and forwards `idempotency_key`.

### Changed (breaking MCP behavior)

- MCP `validate` **and** `submit` now default to `wait=false`, returning after submit/sync; pass `wait=true`
  for the previous blocking final-result behavior. Update prompts/skills that assumed `submit` waited.
- MCP `status` now returns a compact summary without logs and includes a `next` hint (`poll` or `logs`);
  call `logs(job_id)` to fetch log text. The HTTP `/v1/*` and CLI interfaces are unchanged.
- Removed the non-functional `repo` field from the MCP `submit` schema (use `repo_path`).

See [docs/harness-ux-research.md](docs/harness-ux-research.md) for the research and remaining P1/P2 work.

## [1.0.0] — 2026-12-18

The first production release. The CLI, `/v1/*` HTTP API, MCP tools, and
`.dispatch/build.json` schema 2 are the stable 1.x interfaces; see
[docs/versioning.md](docs/versioning.md).

### Added

- Build plans (`.dispatch/build.json` schema 2, legacy `.dispatch.toml`), built-in adapters,
  `dispatch explain`/`validate`, and image discovery.
- Native worker backend for macOS, Linux and Windows (Git Bash), in addition to hardened Linux Docker workers.
- Optional artifacts, JUnit summaries, timing metrics, idempotency keys, resource limits and cross-process
  local fallback slots.
- Documentation: onboarding tracks, deployment templates, and [How dispatch works](docs/how-it-works.md) with
  architecture, placement, lifecycle and sequence diagrams.
- Release policy and project docs: [CHANGELOG.md](CHANGELOG.md), [SECURITY.md](SECURITY.md),
  [CONTRIBUTING.md](CONTRIBUTING.md), [docs/versioning.md](docs/versioning.md).

### Fixed

- Dashboard labels `local` fallback jobs distinctly instead of showing them as `running`.
- Orphaned local fallback jobs are failed by the reaper after two timeout budgets plus stale grace, so they
  cannot stay in the active list forever.
- Stale workers are reported as `stale` by the API, CLI and dashboard; placement continues to require a fresh
  heartbeat.
- Cancelling a `local` job at the hub is rejected with a clear requester-owned message rather than silently
  changing state; the dashboard hides the cancel action for local jobs and their result still completes.

### Changed

- Project documentation and examples use generic hostnames, addresses and paths; personal deployment state is
  not part of the repository.
