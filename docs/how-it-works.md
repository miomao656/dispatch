# How dispatch works — diagrams and state reference

This page explains the moving parts behind `dispatch run`. For the quickest path to a first job, start with
[ONBOARDING.md](../ONBOARDING.md). For the full supported behaviour and its tests, see
[USE-CASES.md](../USE-CASES.md).

## The pieces

```mermaid
flowchart LR
  CLI["CLI / CI"] -->|submit · poll · logs| HUB
  AGENT["MCP bridge<br/>coding agents"] --> HUB
  DASH["Dashboard"] --> HUB
  HUB["Hub :8129<br/>queue · placement · leases"] ---|jobs · hosts| DB[("SQLite")]

  HUB -->|lease| LINUX["Linux worker<br/>Docker containers"]
  LINUX -->|heartbeat · logs · result| HUB
  HUB -->|lease| NATIVE["Native worker<br/>macOS / Windows"]
  NATIVE -->|heartbeat · logs · result| HUB

  CLI -.->|rsync tree directly| LINUX
  CLI -.->|rsync tree directly| NATIVE
```

The hub stores queue state, job history and heartbeats. Workers never need inbound SSH from the hub: they
heartbeat outward and take work from the hub. The **client** syncs the source tree directly to the worker.

## Where will my job run?

```mermaid
flowchart TD
  S([Job submitted]) --> W{"where = local?"}
  W -->|yes| L[Run on the requester<br/>state = local]
  W -->|no| P{"--host given<br/>and worker exists?"}
  P -->|live pin| PL{"Can it take this job now?"}
  PL -->|yes| R[Run on that worker]
  PL -->|busy / draining / full| Q[Wait in queue]
  P -->|no pin, or pin is stale/missing| E{"Any live worker<br/>with needed labels,<br/>a free slot and free repo?"}
  E -->|yes| R2[Run on least-loaded, least-recently-used worker]
  E -->|no, where=remote| Q
  E -->|no, where=auto| L
```

The short rules:

- `where=auto` always has a home for jobs without sidecars: a compatible live worker, otherwise local
  execution. Jobs with `services` require Docker and queue when no eligible Docker worker is available;
  they never use native or local fallback, and `where=local` is rejected at submission.
- `where=remote` waits in the queue instead of falling back to local.
- `--host NAME` **prefers** a worker: a live but busy/draining pinned worker keeps the job queued; a
  stale/offline pin falls through to another live worker (or local for auto jobs).
- Among equally loaded workers eligible at submit, reroute, or queued assignment time, placement prefers the
  least-recently-used host (then name), so sequential and burst auto jobs rotate across available workers
  rather than always choosing the first one. Submit and queued placement share one serialized planner so
  concurrent submissions cannot reuse a stale snapshot.
- One repository runs at most once on a given worker at a time; caches are not concurrency-safe.
- A worker must be `ready` **and** heartbeating recently to receive work. An old heartbeat is shown as
  `stale` in the dashboard and CLI; it is skipped by placement.
- Protocol-1/legacy workers can take generation-1 jobs only. Retries wait for a protocol-2 worker, and a
  fresh worker still reporting the same job id in `running` cannot be assigned or leased that job again.

## Job lifecycle

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> pending_sync: assigned to a worker
  queued --> local: auto fallback, no eligible worker
  pending_sync --> ready: client synced the tree
  ready --> running: worker leases the job
  running --> done: exit 0
  running --> failed: non-zero or timeout
  running --> ready: lease lost, one retry
  queued --> failed: stale before progress
  pending_sync --> failed: stale before progress
  ready --> failed: stale before progress
  queued --> cancelled
  pending_sync --> cancelled
  ready --> cancelled
  running --> cancelled
  local --> done: local-result exit 0
  local --> failed: error, timeout or missing result
  done --> [*]
  failed --> [*]
  cancelled --> [*]
```

## What happens during one job

```mermaid
sequenceDiagram
  participant C as Client (CLI / MCP)
  participant H as Hub
  participant W as Worker
  C->>H: POST /v1/jobs
  H-->>C: job id + placement
  alt remote worker assigned
    C->>W: sync tree over ssh/rsync
    C->>H: mark job ready
    W->>H: heartbeat claims lease
    W->>H: stream logs, finish with exit code
  else local fallback
    C->>C: run command with timeout
    C->>H: POST local-result
  end
  C->>H: read final job + log
```

## Sync, caches and detached waits

- **Sync is client-side.** The client rsyncs (or streams a tar fallback) the working tree straight to the
  worker's `workspace_root`; the hub never carries source. Sync excludes generated/secret paths
  (`build`, `.gradle`, `.gradle-user`, `node_modules`, `keystore`, `*.jks`, `local.properties`, and root-level
  `coverage/` unless it contains tracked source), while nested source packages such as
  `feature/workshifts/coverage` are kept. A repo-root `.dispatchignore` adds user patterns consistently to
  rsync, the tar fallback and `tree_id` (name patterns match at any depth; patterns with `/` match from the
  root; no negation or `**` recursion). `tree_id` hashes staged changes plus untracked (including ignored)
  files that sync will copy, while excluded tracked changes are ignored for cache identity.
- **Git metadata.** `.git` is synced by default (opt out by adding `.git` to `.dispatchignore`) so validators
  that call `git ls-files`/`git show`/`git log` work on the worker. For linked worktrees the client builds a
  standalone temporary git dir from the common object/ref store plus the worktree's HEAD/index, and ships it
  to `workspace/.git`; the worker checkout then has the worktree's commit and tracked-file index.
- **One syncer per job.** Local clients (`sync-agent`, inline `run`/`prepare`/`retry`) take a host-local
  per-job lock, re-check that the job is still `pending_sync`, then sync and mark it `ready` under that
  lock. Concurrent clients wait and skip the sync if another already advanced the job.
- **Two caches.** The hub's result cache keys a full job identity (tree, command, image, needs, env, services,
  install, caches, CPU/memory) and replays successful logs immediately. Worker caches are directories under
  `cache_root` mounted into the job (Docker) or symlinked into it (native); Gradle projects get a `.gradle-user`
  cache by default, and Cargo examples use `target=rust-target`. Caches are per worker and LRU-pruned only
  while idle.
- **Worker inventory.** Heartbeats carry the agent version, feature flags (`docker`, `install`, `services`,
  `native`), disk/cache headroom and Docker image inventory (including derived `dispatch-deps:*` tags and
  last-used timestamps). `dispatch hosts`, `dispatch images`, `dispatch doctor` and `dispatch explain`
  preflight use it; install jobs only lease to workers that advertise `install`.
- **Failure diagnosis and retries.** `Manager.public` derives a `failure` block for failed/cancelled jobs
  (kind, summary, hint, optional suggested `install` commands). `retry` accepts extra `install` commands; the
  dashboard and CLI can apply the suggestion (`--fix`). Retried or dashboard-submitted jobs wait in
  `pending_sync` until a sync client (`dispatch retry` inline or `dispatch sync-agent`) uploads the checkout.
- **Preflight and derived images.** `dispatch explain` reports worker eligibility, base-image presence, the
  computed `dispatch-deps:<hash>` tag and whether it is cached; `dispatch prepare` prewarms it. Derived
  images track last use and are TTL/LRU-pruned on idle (`--deps-ttl-days`, `--deps-max`).
- **Bounded MCP waits.** `submit`/`validate` default to `wait=false`. With `wait=true`, the bridge starts a
  detached `dispatch.follow` helper and waits up to a 25-second budget (HTTP 30 s); it returns the final
  summary if the job finishes, otherwise the submitted job id while sync/local follow-up keeps running. The
  helper survives the bridge, so a long local build is not lost if the harness bridge exits. `where=auto`
  with `wait=true` is placed as `remote` so a bounded wait does not become an implicit local build; explicit
  `where=local` runs in the detached helper.
- **Freshness checks.** `dispatch doctor` compares local/hub versions, flags long-lived `dispatch-mcp` bridge
  processes that predate the installed source (with their parent), warns about outdated worker agents/features,
  and can terminate stale bridges with `--fix`. `dispatch --version` / `dispatch-mcp --version` print the
  versions on each side.

## Plain-English state guide

| State | What it means | What to do |
|---|---|---|
| `queued` | Waiting for a matching worker or for a pinned/remote slot. | Wait, or check `dispatch hosts`; a worker that is `stale` is skipped. |
| `pending_sync` | Assigned to a worker; the client must sync the tree before it can start. | Usually brief. If it goes stale, the reaper fails it; run again. |
| `ready` | Tree synced and waiting for the worker to lease/start the job. | Wait; it will become `running` on a heartbeat. |
| `running` | A worker is executing the job. | Read logs, or cancel from the hub (the worker is told on its next heartbeat). |
| `local` | Fallback execution on the **requesting device** (no eligible worker). | It finishes via the client's `local-result`. It cannot be cancelled from the hub; stop the local command at the requester. |
| `done` / `failed` / `cancelled` | Terminal states; retryable and eventually expired after job retention. | `dispatch logs <id>` or the dashboard. |

### Useful details

- **Stale hosts:** a worker with an old `last_seen` is shown as `stale`, not `ready`. The stored configured
  status remains `ready`, but placement and the public API treat it as stale until a fresh heartbeat arrives.
- **Orphaned local jobs:** if a client crashes or never posts `local-result`, the hub reaper eventually marks
  the `local` job `failed` with `stale: local runner result missing`. The grace period is
  `2 × timeout_s + stale_after` (one timeout budget to wait for a local slot, one to run, plus stale grace).
- **Attempt identity:** local results and artifacts, like remote attempt requests, carry `generation`.
  Stale writers receive 409 and cannot overwrite a newer attempt; generation-1 legacy messages may omit it.
- **Artifacts and probes:** artifact files are staged and published only after the attempt CAS succeeds;
  retention rechecks the row before deletion. Probe output and exception text are not public log or
  service-status details.
- **Cancelling local work:** a `local` job is owned by the requester, so the hub rejects cancel with a clear
  message rather than pretending it stopped. Use `--where remote` when you need hub-managed cancellation.
- **Progress bars mean lifecycle, not build progress.** They show where a job is in the dispatch pipeline, not
  how much of the build is complete.

See [README.md](../README.md) for installation and CLI usage, or [ONBOARDING.md](../ONBOARDING.md) for a
five-minute walkthrough.
