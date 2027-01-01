<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo-light.svg" alt="dispatch" width="104">
  </picture>
</p>

<h1 align="center">dispatch — agentic task runner manager</h1>

<p align="center"><strong>Queue a build or test from any agent or laptop, run it on a free worker, get the log back.</strong><br>
No inbound ports on workers, warm caches, streamed logs, a friendly dashboard, and an MCP bridge for coding agents.</p>

<p align="center">
  <a href="https://github.com/miomao656/dispatch/actions/workflows/tests.yml"><img src="https://github.com/miomao656/dispatch/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="https://github.com/miomao656/dispatch/releases/latest"><img src="https://img.shields.io/github/v/release/miomao656/dispatch" alt="latest release"></a>
</p>

<p align="center">
  <a href="ONBOARDING.md">Five-minute onboarding</a> ·
  <a href="docs/how-it-works.md">How it works</a> ·
  <a href="docs/harness-integration.md">MCP harness setup</a> ·
  <a href="USE-CASES.md">Supported use cases</a>
</p>

`dispatch` is a small control plane plus lightweight worker agents for running build and test jobs. A coding
agent, CLI user, CI job, or dashboard submits a command; the hub places it on an eligible worker; the client
syncs the source tree straight to that worker; and the worker streams logs and reports the result.

**Highlights**

- **Any harness or shell** — CLI, MCP, and an HTTP API; agents get `submit`, `validate`, `explain`, logs, and retries.
- **Fast, safe workers** — Docker jobs drop all capabilities and run non-root; native macOS/Windows workers are supported.
- **Warm caches** — per-worker dependency caches (including Gradle by default), result caching, and no inbound ports.
- **Clear operations** — a responsive dashboard with the Job log / events card on top, New job form,
  failure hints and retry-with-fix, filters/search, host load, notifications, retries and artifacts.
- **Plan-aware, diagnosable runs** — `run` inherits build-plan defaults, `explain` shows preflight/derived-image
  cache status and advice, failures carry a kind/summary/hint (+ install fix), and `retry --fix` recovers.
- **Easy upgrades** — `dispatch doctor` compares CLI/hub versions, flags stale MCP bridges (with parent) and
  outdated workers, and can terminate stale bridges with `--fix`.

## Quick start

### Use an existing hub

You need the hub URL and a client token. With the bootstrap wrappers, configuration lives in
`~/.config/dispatch/client.env`:

```bash
./bootstrap.sh client                 # or: uv tool install "git+https://github.com/miomao656/dispatch@v2.7.2"
dispatch doctor                       # local + hub versions match, no stale MCP bridges
dispatch hosts                        # live workers say "ready"; stopped ones are "stale"
dispatch run --repo ~/projects/my-app --image python:3.14-slim -- 'python3 -m pytest -q'
dispatch jobs && dispatch logs <job-id>
```

Run the same command again and dispatch replays the result from its result cache in milliseconds.
Throughout this README, `my-app`, `hub.example`, `worker-a` and `/home/worker` are placeholders.

### Run your own hub and worker

```bash
# on the always-on hub
export DISPATCH_TOKEN=$(openssl rand -hex 16)
./bootstrap.sh hub                    # venv + token env file + systemd --user unit on :8129

# from your workstation
export DISPATCH_TOKEN=<same token>
export DISPATCH_URL=http://<hub>:8129
./bootstrap.sh client
dispatch host-add worker-a --slots 3 --labels linux --uid 1000   # prints the host token once

# on the worker host
export DISPATCH_URL=http://<hub>:8129
export DISPATCH_HOST_TOKEN=<host token>
./bootstrap.sh worker
```

`./bootstrap.sh status` checks what is installed and reachable. See [ONBOARDING.md](ONBOARDING.md) for the
five-minute walkthrough and [deploy/README.md](deploy/README.md) for hub, Docker, systemd and native-worker
templates.

### Connect an agent harness

```bash
# DSH: add the mcp-dispatch entry from docs/harness-integration.md to ~/.dsh/cordis.patch.yml
pi mcp add dispatch -- ~/.local/bin/dispatch-mcp
opencode mcp add dispatch --global -- ~/.local/bin/dispatch-mcp
```

Start a fresh harness session after changing MCP configuration, then ask the agent to validate a repo:

```text
validate(repo_path="~/projects/my-app")   # resolves the build plan; returns a job id (wait=false)
status(job_id)                            # compact state + next hint
logs(job_id, tail=200)                    # read the output
```

See [Running jobs from MCP](#from-an-mcp-harness) and [docs/harness-integration.md](docs/harness-integration.md).

### Everyday commands

| Command | What it does |
|---|---|
| `dispatch hosts` | List workers with status, slots, agent version/features, disk/cache and image inventory. |
| `dispatch run --repo PATH [-- CMD…]` | Submit, sync and wait; inherits the build plan and overrides only the flags you pass. |
| `dispatch validate --repo PATH [--cmd CMD…] [--wait]` | Run a repo's `.dispatch/build.json` / `.dispatch.toml` / detected plan (optional command override). |
| `dispatch explain --repo PATH` | Show the resolved plan, advice and worker preflight (base/derived image cache status). |
| `dispatch prepare --repo PATH` | Prewarm the plan's derived dependency image on a Docker worker. |
| `dispatch init --repo PATH [--print] [--force]` | Detect a project and write a starter `.dispatch/build.json` (Gradle compileSdk → image/android_sdk). |
| `dispatch jobs` · `dispatch status <id>` · `dispatch logs <id> [-f]` · `dispatch watch <id>` | Inspect jobs, follow logs and state until terminal. |
| `dispatch cancel <id>` · `dispatch retry <id> [--fix] [--install CMD] [--wait]` | Cancel active work, retry a terminal job, or apply a failure's suggested fix. |
| `dispatch sync-agent [--root DIR] [--once]` | Sync `pending_sync` jobs from local checkouts (enables dashboard/retry jobs). |
| `dispatch ack-cancel <id>` | Acknowledge cancellation after confirming a dead worker. |
| `dispatch doctor [--fix]` | Compare local/hub versions, flag stale bridges (with parent) and worker version/feature gaps. |
| `dispatch --version` · `dispatch-mcp --version` | Print the installed CLI / bridge version. |
| `dispatch images [--host HOST]` · `dispatch metrics` | Show images plus worker inventories (derived images, size, age/last used) or Prometheus metrics. |
| `dispatch host-add` / `host-rotate` / `host-remove` / `drain` / `undrain` | Manage workers. |

## How it works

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

1. A client submits a job (CLI, MCP bridge, or dashboard).
2. The hub places it on an eligible worker, queues it, or falls back to local execution when allowed.
3. The client syncs the working tree **directly to the chosen worker** — never through the hub.
4. The worker runs the command in a disposable container (or natively), streams logs, and reports the result.
5. Results are cached by tree, command, image, labels, environment, services, caches, CPU and memory.

### Placement in brief

- `--where auto` (default) runs on a compatible live worker, or locally if none can take the job.
- `--where remote` waits in the queue instead of falling back to local.
- `--host NAME` prefers that worker: a live but busy or draining pin waits; a stale/offline pin falls through to
  a live worker or local fallback.
- Among equally loaded workers, the least-recently-used host wins (then name), so sequential or burst auto jobs
  rotate across workers. Submit placement is serialized and queued jobs use the same planner on heartbeat.
- One repository runs at most once on a given worker at a time; caches are not concurrency-safe.
- Jobs with `services` are Docker-only: `where=local` is rejected (`services require a Docker worker`) and
  `where=auto` queues instead of falling back.
- A worker is eligible only while `ready` and heartbeating recently; an old heartbeat is shown as `stale`.

For diagrams and every job state, see [docs/how-it-works.md](docs/how-it-works.md).

## Running jobs

### From an MCP harness

| harness | configuration |
|---|---|
| DSH | `mcp-dispatch` in `~/.dsh/cordis.patch.yml` (stdio → `~/.local/bin/dispatch-mcp`); `build-validation` skill installed by `bootstrap.sh client` |
| pi | `pi mcp add dispatch -- ~/.local/bin/dispatch-mcp` |
| opencode | `opencode mcp add dispatch --global -- ~/.local/bin/dispatch-mcp` |
| generic | `{"mcpServers": {"dispatch": {"command": "/path/to/dispatch-mcp"}}}` |

The bridge exposes eleven tools: `validate`, `explain`, `submit`, `status`, `jobs`, `logs`, `cancel`, `retry`,
`ack_cancel`, `hosts`, and `images` (DSH exposes them as `mcp__dispatch__*`; pi/opencode use `dispatch_*`).

The shortest agent workflow:

1. `validate(repo_path)` — reads `.dispatch/build.json` schema 2, legacy `.dispatch.toml`, built-in adapters,
   or auto-detection. Defaults: `where=remote`, `wait=false`, `timeout=1800`, `needs=["linux"]`.
2. `status(job_id)` — compact summary with `placement`, `terminal`, `cancellable`, and a `next` hint.
   Recover a lost id with `jobs(limit=..., repo=..., repo_path=..., state=..., host=..., since=...)`.
3. `logs(job_id, tail=...)` — read output on demand. `explain(repo_path)` shows the resolved plan without
   submitting; `submit(repo_path, cmd=..., image=...)` is the custom-command override.

**Blocking waits:** `validate`/`submit` default to `wait=false`. With `wait=true`, the call waits up to a
25-second budget (MCP HTTP timeout 30 s) and returns either the final summary or the submitted job id to poll.
Sync and local follow-up continue in a detached `dispatch.follow` helper process, so they survive the bridge
process; `where=auto` with `wait=true` is placed as `remote` so a bounded wait does not become an implicit
local build. Explicit `where=local` runs in the detached helper. Blocking responses do not inline logs.

The bridge supports modern MCP (`2026-07-28`: `server/discover`, stateless `_meta`, `resultType`) and legacy
`initialize` clients through `2025-06-18`. Failed tool calls set `isError` in their JSON payload; job summaries
include `repo_path` so same-named checkouts are distinguishable. Verify a fresh bridge with
`dispatch-mcp --version` and `dispatch doctor`. Per-harness wiring and reload semantics are in
[docs/harness-integration.md](docs/harness-integration.md).

### Build plans

Put a `.dispatch/build.json` at the repository root (schema 2, JSON). Fields:

| Field | Meaning |
|---|---|
| `adapter` | `cargo`, `pytest`, `node`, or `gradle` defaults; `cmd` overrides the default command. |
| `cmd` · `workdir` · `setup` | Command argv; relative working directory; shell setup steps before `cmd`. |
| `install` | Root shell commands run once to bake dependencies into a cached worker image (see below). |
| `android_sdk` · `apt` | Declarative presets compiled into `install` commands (`sdkmanager --install …` / `apt-get install …`). |
| `image` · `needs` · `where` · `host` | Container image, worker labels, placement, and optional worker pin. |
| `cache` | Persistent worker caches as `PATH=KEY` entries. |
| `env` · `services` | Job environment and Docker sidecar definitions (see below). |
| `artifacts` · `test_summary` | Files to return as a tarball; `junit` adds a pass/fail summary. |
| `timeout_s` · `cpus` · `memory_mb` | Execution timeout and Docker resource limits. |

```json
{
  "schema": 2,
  "adapter": "cargo",
  "workdir": "crates/app",
  "setup": ["echo preparing"],
  "cmd": ["cargo", "test", "--workspace"],
  "cache": ["target=rust-target"],
  "artifacts": ["junit.xml"],
  "test_summary": "junit",
  "needs": ["linux"],
  "timeout_s": 1800
}
```

The legacy flat `.dispatch.toml` remains supported:

```toml
image = "engine-ci:1.100.1"
cmd = ["cargo", "test", "--workspace"]
cache = ["target=rust-target"]   # converted to [{path: "target", key: "rust-target"}]
setup = ["echo preparing"]
install = ["apt-get update && apt-get install -y jq"]
workdir = "crates/app"
where = "remote"
timeout_s = 1800
```

`install` is a list of shell commands (at most 32, each up to 8192 characters) run once **as root** during a
generated `docker build` derived from `image`; the result is cached on the worker as an image tagged
`dispatch-deps:<hash>` (keyed by the base image ID, the commands, and any plan `env` passed as build args).
The job then runs as the normal unprivileged uid in that derived image, and later jobs reuse the cached
image. Install commands run through `sh -c 'set -e; …'`; the temporary build context contains only the
generated Dockerfile (no workspace, cache or secret mounts). Use them for missing system or SDK dependencies
(`apt-get`, `sdkmanager`, …). `install` jobs require a Docker worker: auto placement queues until one is
available, `where=local` is rejected, and native/local execution refuses them. `setup` remains per-job
non-root shell steps run before `cmd`.

`android_sdk` and `apt` are optional package presets. `android_sdk: ["platforms;android-37.1"]`
compiles to `sdkmanager --sdk_root=/opt/android-sdk-linux --install 'platforms;android-37.1'`; `apt: ["jq"]`
compiles to a non-interactive `apt-get update && apt-get install -y --no-install-recommends jq`. They append
to explicit `install` commands; an explicit `install` override (CLI/MCP/API) replaces both. `dispatch init`
uses these presets when it detects a project.

### Diagnosing failures, retries and preflight

Failed jobs carry a `failure` block in the API, `dispatch status`, MCP `status`/`logs`, and the dashboard log
panel: `kind` (`environment`, `resource`, `timeout`, `infra`, `build`, `test`, `cancelled`), a plain-language
`summary`, a `hint`, and — for known infrastructure gaps such as a missing Android SDK platform — `install`
commands that fix it.

```bash
dispatch retry <job-id> --fix            # append the failure's suggested install commands and requeue
dispatch retry <job-id> --install CMD    # append your own install command
dispatch retry <job-id> --wait           # sync/requeue and follow to completion
```

`dispatch run` now inherits `image`, `cmd`, `env`, `cache`, `needs`, `where`, `timeout_s`, `install` and
`android_sdk`/`apt` from the repo's build plan; flags you pass override only those fields. `dispatch validate`
accepts a trailing `--cmd ...` override. `dispatch explain` adds `advice` (for example, “compileSdk 37.1 is not
covered by this image; add android_sdk”) and `preflight`: per-worker eligibility, missing labels, Docker/agent
`install` support, base-image presence, the computed `dispatch-deps:<hash>` tag and whether it is cached
there. `dispatch prepare --repo PATH` submits a no-op job with the plan's install steps to prewarm that image.
`dispatch init --repo PATH` detects Cargo/Gradle/Python/Node projects and writes a starter plan (Gradle:
auto-selects `dispatch-android-sdk:37` for compileSdk 37 and adds the matching `android_sdk` package).

`env` maps variable names to string values for the job container; `services` declares Docker sidecars with a
unique DNS-safe `name`, a safe `image`, optional string `env`, and a required `ready` probe (non-empty shell
string or non-empty argv list):

```json
{
  "schema": 2,
  "image": "python:3.13-slim",
  "env": {"TEST_DATABASE_URL": "postgresql://postgres:5432/app"},
  "services": [{
    "name": "postgres",
    "image": "postgres:18",
    "env": {"POSTGRES_DB": "app"},
    "ready": ["pg_isready", "-U", "postgres"]
  }],
  "cmd": ["python3", "-m", "pytest", "-q"]
}
```

The CLI accepts the same declarations directly:

```bash
dispatch run --repo ~/projects/my-app --image python:3.14 \
  --env TEST_DATABASE_URL=postgresql://postgres:5432/app \
  --service '{"name":"db","image":"postgres:18","ready":"pg_isready"}' \
  --install 'apt-get update && apt-get install -y jq' \
  -- 'python3 -m pytest -q'
```

Plans allow at most 8 services, 64 env entries per mapping, 8192-character env values, and
4096-character readiness probes (string or joined argv), and 32 install commands of up to 8192 characters
each; NUL is rejected. `explain` redacts env values.
**Plan env is not a secret store:** values are stored plaintext in hub SQLite and sent to the worker lease —
do not put secrets in build plans.

For builds with dependencies and environment setup, combine the plan fields: `image` supplies the toolchain;
`install` / `android_sdk` / `apt` run once as root and are baked into the cached `dispatch-deps:<hash>` image
(plan `env` is available as build args there); `env` sets runtime variables; `setup` runs per-job non-root
preparation before `cmd`; `cache` mounts persistent dependency caches; `services` adds Docker sidecars.
`install` and `services` require a Docker worker (not native/local), and the worker needs network access
while `install` builds the derived image; `setup` cannot write root-owned system/SDK paths. Use
`dispatch explain --repo .` to inspect the resolved plan, preflight and derived-image cache status,
`dispatch prepare --repo .` to prewarm it, then `dispatch validate --repo .` to run.

Without a plan, detection covers:

| Project | Marker | Default image | Default command |
|---|---|---|---|
| Cargo | `Cargo.toml` | `engine-ci:1.100.1` | `cargo test --workspace` |
| Gradle | `gradlew` | `ghcr.io/cirruslabs/android-sdk:36` | `./gradlew test` |
| Python | `pytest.ini` / `tox.ini` / `pyproject.toml` | `python:3.14-slim` | `python3 -m pytest -q` |
| Node | `package.json` | `node:24-bookworm` | `npm test` |

Explicit CLI/MCP overrides win. `dispatch explain --repo <path>`, `dispatch validate --repo <path> --wait`,
and `dispatch images` expose the same plan resolution from the shell.

### Gradle and Android

Auto-detected Gradle jobs mount a persistent workspace-root `.gradle-user` cache and set a relative
`GRADLE_USER_HOME` (`.gradle-user`, or `../` back to the workspace root when `workdir` is set). The same
default works in Docker, on native workers, and in local fallbacks: the Gradle wrapper and dependency jars
download once per worker/cache instead of once per job.

The built-in Gradle image is `ghcr.io/cirruslabs/android-sdk:36`, which ships Android API 36. For projects
that compile against **API 37**, build the optional worker image from
`deploy/Dockerfile.android-sdk37` and load it on every worker before submitting:

```bash
docker build -t dispatch-android-sdk:37 -f deploy/Dockerfile.android-sdk37 .
docker save dispatch-android-sdk:37 | ssh worker-a docker load
```

Then reference it in a build plan (example for an Android repo with the wrapper under `androidApp`):

```json
{
  "schema": 2,
  "adapter": "gradle",
  "image": "dispatch-android-sdk:37",
  "workdir": "androidApp",
  "android_sdk": ["platforms;android-37.1"],
  "env": {
    "ANDROID_HOME": "/opt/android-sdk-linux",
    "ANDROID_SDK_ROOT": "/opt/android-sdk-linux",
    "GRADLE_USER_HOME": "../.gradle-user"
  },
  "cache": [".gradle-user=ptaide-gradle-user"],
  "cmd": ["./gradlew", ":app:compileDevelopmentDebugKotlin", "--console=plain"],
  "needs": ["linux"],
  "where": "remote",
  "timeout_s": 1800
}
```

The baked image ships `platforms;android-37.0`; when the project needs another installed SDK component (for
example `compileSdk 37.1`, or `build-tools;37.0.0`), declare it with `android_sdk` (or raw `install`). The
agent runs `sdkmanager` once as root in a generated Docker build, caches the resulting `dispatch-deps:<hash>` image on that worker, and later jobs start from it without
writing to the read-only image. No per-job SDK cache copy is needed; only the Gradle cache is mounted. Keep
`--cache-max-mb` large enough for all caches on a host (for example `--cache-max-mb 12288` when Cargo and
Gradle caches share a worker). See [deploy/README.md](deploy/README.md) for the image recipe and deployment
details.

### Caching

Two different caches matter:

- **Result cache (hub):** an identical tree + command + image + needs + env + services + install + caches +
  CPU/memory budget replays the prior successful log instantly. Artifact requests bypass the result cache,
  and failed jobs are never cached.
- **Persistent worker caches (`cache_root`):** `cache` entries (`PATH=KEY`) are mounted into the job workspace
  (Docker) or symlinked there (native). Gradle has one by default; Cargo examples use `target=rust-target`.
  Caches are per worker, not shared across hosts, and are LRU-pruned to `--cache-max-mb` (default 4096 MB)
  only while the worker is idle.

### Sidecars, env and budgets

Each job with `services` gets a private `dispatch-<job>-net` user-defined network; a service is reachable by
its `name` alias. The agent starts services, polls each `ready` probe inside its container (60-second
default timeout), attaches the job container to the network, and removes service containers and the network
on success, failure, timeout, or cancellation.

After readiness, a monitor probes each service's `ready` command every `service_health_interval` seconds
(default 5). Two consecutive failures mark the service unhealthy, log
`agent error: service <name> became unhealthy during job`, kill the main container, and make the attempt exit
125. The monitor stops and joins before cleanup on every path; jobs without services never start one. Raw
probe stdout/stderr and exception text are never copied into public logs or service status.

Job `cpus` and `memory_mb` are a total budget shared by the main container and all sidecars
`N = 1 + len(services)`: CPU is `total / N` per container, memory is `total // N` with the remainder assigned
to the main container, and the server requires `memory_mb >= 8*N`. Without services the limits apply
per container as before.

Sidecars use `--init`, `no-new-privileges`, and a PID limit. They intentionally keep the **image-default
user and capabilities** — the documented exception to main-container hardening — because official entrypoints
may need to drop privileges themselves. They have no host ports, are isolated on the per-job network, and
receive the aggregate-budget shares above. Docker execution uses one execute-wide deadline, including sidecar
setup; the job runner receives only the remaining positive timeout.

Public job responses expose sorted `env_keys`, safe sidecar metadata (`name`, `image`, sorted `env_keys`),
and parsed `service_status` (`name` and validated `state` only); env values, ready commands, and probe details
are never included. `/v1/metrics` includes a `dispatch_jobs_with_services` gauge.

## Operating dispatch

### Dashboard

Open `http://<hub>:8129/` and paste the client token (masked with a show/hide toggle). The dashboard has:

- a connection-health pill and version in the header;
- a **New job** form at the bottom of the page (repo/checkout path, image, command, workdir, needs, timeout,
  install lines, env lines) with **Load from job** templates and a live preview of eligible workers, cached
  image, install count and sync requirement;
- summary cards that filter **All / Active / Passed / Failed / Cancelled**;
- text search across job id, repo, host, state and image;
- an auto-refresh toggle (2 s default) and **Refresh** button;
- a refresh that fetches status, hosts and the latest 100 jobs in parallel (with `total_matching` shown when
  older jobs are outside the loaded window) and skips rewriting unchanged job/host tables;
- job progress (queued → syncing → ready → running/local → done; lifecycle, not build percentage), elapsed
  time, test counts, exit code, cache hit, queue reason, failure summary and actions (Logs / Cancel /
  Retry / Retry with fix / Artifact);
- the **Job log / events** card pinned at the top, with copy/clear controls and auto-refresh for the selected
  job; it keeps the full log and now also shows the failure diagnosis (kind, summary, hint and **Retry with
  fix**); job ids copy on click;
- deep-linkable job URLs (`/#job/<id>`), a browser title badge for unseen finished jobs, an optional
  **Notify** toggle for desktop notifications on job completion, and a **High contrast** toggle;
- keyboard shortcuts (`/` focus search, `r` refresh, `?` shortcut list, `Esc` clear search/log) and
  screen-reader state announcements without reading every log line;
- hosts with local/remote scope, OS, labels, load, status, agent version, install capability, free disk,
  cache usage, derived-image count/size (with a warning when derived images accumulate), and
  edit/drain/rotate/remove actions plus add/edit settings.

Dashboard **New job** and **Retry** submit jobs whose source still needs to reach the worker. Run
`dispatch sync-agent` on a host with the checkout (optionally `--root DIR` to restrict allowed checkouts);
it polls `pending_sync` jobs, syncs local `repo_path`s, and marks them ready. `dispatch retry <id>` on the
checkout host syncs inline, while `--no-sync` leaves syncing to the agent. Without a sync client the job
stays `pending_sync`/`queued` and the CLI explains why.

Job completion webhooks are opt-in: start the hub with `--webhook-url` or `DISPATCH_WEBHOOK_URL`. Terminal
finish/cancel/failure transitions POST JSON with `event: "job_finished"`, `text`/`message`, `job_id`,
`repo`, `state`, `exit_code`, `host`, `duration` and `failure` (no env values or logs). The `text`/`message`
fields work with chat/ntfy-style webhooks.

A worker that misses its heartbeat is shown as `stale` and skipped by placement. `local` jobs execute on the
requesting device and cannot be cancelled from the hub; stop them there or use `--where remote`. The layout
collapses to one column on narrow screens.

`dispatch metrics` emits Prometheus text. `dispatch host-rotate <name>` and `dispatch host-remove <name>`
manage workers. If a worker dies with a job running, dispatch reroutes it to another live worker (the client
re-syncs and continues) or, for auto jobs with no replacement, falls back to local execution; a second loss
fails it.

### Versions, health and upgrades

- `dispatch --version` and `dispatch-mcp --version` print the locally installed versions.
- `dispatch doctor` checks that the CLI/package version matches the hub's `/healthz` version, flags any
  long-lived `dispatch-mcp` bridge process that started before the installed source changed (with its
  parent, e.g. `dsh` or `pi-web`), and warns about workers whose agent version/features lag the hub (an
  old Docker agent without `install` support cannot run install jobs). It exits non-zero on any issue;
  `dispatch doctor --fix` terminates stale bridge processes so the harness can respawn them.
- After upgrading client-side code, start a fresh harness session/reload the MCP bridge so long-lived sessions
  pick up the new bridge code. The hub upgrade itself is a service restart; state lives in SQLite.
- `GET /healthz` is unauthenticated and returns `{"ok": true, "version": "2.7.2"}`; all `/v1/*` endpoints need
  the bearer token.

### Artifacts, timings and limits

`--artifact 'junit.xml'` (repeatable; relative globs and directories allowed) returns matching workspace files
as one `tar.gz` per job. JUnit XML inside is summarized (`passed/tests`, failures/errors/skipped, failed case
names) on the dashboard and job API; `GET /v1/jobs/{id}/artifact` downloads it. Bundles are capped at 25 MiB,
stored under `artifact_root`, and removed with retention.

Requeue leaves the old artifact and clears stale metadata; the next successful retry lease removes the old
tarball before the new attempt starts. Uploads are staged and published only after the state/generation CAS
succeeds; failed CAS or replacement leaves the live file untouched. Retention rechecks the row under the
attempt lock. If stale artifact removal fails, the retry lease is rolled back to `ready` and the heartbeat
returns a clear HTTP 409.

`--idempotency-key KEY` deduplicates submits. For jobs without sidecars, `--cpus` and `--memory-mb` apply
per-container Docker limits; with sidecars they are aggregate budgets as described above. Local fallback
honors `--timeout` (exit 124 on expiry). `DISPATCH_LOCAL_SLOTS` (default 1) and `DISPATCH_LOCAL_LOCK_DIR` cap
concurrent local-fallback runs across processes. Job responses include `timings` (`synced_at`, `started_at`,
`finished_at`, `wait_seconds`, `run_seconds`); `/v1/metrics` adds wait/run sums, cache-hit count, artifact
bytes and the services gauge.

### Hosts, SSH and native workers

The dashboard **Host settings** form and `POST`/`PATCH /v1/hosts` manage name, SSH target, labels, slots, uid
and workspace root; host actions edit, drain/undrain, rotate a token, or remove. The SSH target (`ssh_host`)
is used by the client to sync the tree: hostname, DNS name or IP, or `user@host`. `dispatch host-add
--ssh-host` sets it at creation; jobs carry it as `ssh_host` and old rows migrate to the host name.

A native worker runs `dispatch-agent --backend native` (no Docker). On macOS use labels `darwin,macos`; on
Windows use Git Bash and label `windows`. Jobs requesting a native-only label route to a live matching worker;
with none registered, `where=auto` falls back locally and `where=remote` queues. Native workers ignore
`image` and Docker CPU/memory limits; install project toolchains (Xcode, Rust, etc.) on the worker itself.
They require Python 3.9+ and a POSIX `sh` (Git Bash on Windows) and have no container isolation. See
[docs/macos-native-worker.md](docs/macos-native-worker.md) for macOS verification notes and limits.

```sh
dispatch host-add mac-runner --slots 1 --labels darwin,macos \
  --ssh-host user@worker.example --workspace-root /Users/you/dispatch/ws --uid 501
dispatch-agent --backend native --name mac-runner \
  --server http://<hub>:8129 --token "$DISPATCH_HOST_TOKEN" \
  --slots 1 --labels darwin,macos \
  --cache-root /Users/you/dispatch/cache --workspace-root /Users/you/dispatch/ws
```

Native workers check cancellation before setup and before launching the process. Custom Docker runners used
with job env must accept `env` and `cancel_event` keywords or `**kwargs`; legacy signatures fail clearly
instead of silently dropping values or spawning after cancellation. Cancellation at the process/container
launch boundary returns exit 125 after the process or container is stopped.

### Worker cleanup and caches

The agent cleans up after every build; no cron or manual sweep is needed for normal operation:

- **Finished workspaces are removed immediately** when the attempt is reported (success, failure, timeout,
  cancel). Source is re-synced per job; caches live under `cache_root`. The `--workspace-ttl` sweep (default
  1800 s) is only the crash fallback and spares active workspaces.
- **Orphan containers** carry `dispatch.managed=1` and `dispatch.job=<id>` labels plus `--init`; containers
  whose job is no longer running are killed and force-removed on housekeeping. Timeouts and broken log pipes
  also kill and `docker rm -f` the container, with a client-side fallback.
- **Retry preflight:** a lease with `generation > 1` removes stale managed containers and networks carrying
  the same `dispatch.job=<id>` label first. Listing/removal failure logs `agent error:` and exits 125;
  generation-1 attempts skip preflight.
- **Cleanup failures stay pending** instead of being acknowledged: failed sidecar/network removals remain
  tracked and the job stays `running` while housekeeping retries. Cancelled jobs can be retried only after
  `cancel_ack=1`, even when the recorded worker is stale or missing. Cleanup retries are serialized with new
  job starts.
- **Caches** (`cache_root`) are LRU-pruned to `--cache-max-mb` (default 4096 MB) only while the worker is
  idle — never while a job may hold a cache mount. On hosts that mix large Cargo and Android caches, raise
  the limit explicitly (for example `--cache-max-mb 12288`).
- **Native workers** perform the same workspace/cache cleanup and skip Docker sweeps; timeout/cancel kills the
  job process group.
- **Dangling untagged images** are pruned at most once per hour while idle (`image_prune_interval`, 3600 s).
  Tagged pre-pull images are never removed automatically; prune obsolete tags by hand. Keep the pre-pull list
  (`engine-ci:1.100.1`, `python:3.14-slim`, `node:24-bookworm`, `ghcr.io/cirruslabs/android-sdk:36`,
  optional `dispatch-android-sdk:37`) and the current `dispatch-agent:<version>`. Derived dependency images
  (`dispatch-deps:<hash>`, label `dispatch.deps=1`) are tracked for last use and pruned on idle by
  `--deps-ttl-days` (default 14) and `--deps-max` (default 4, oldest least-recently-used removed first).
  `dispatch images [--host HOST]` shows each worker's inventory with size, creation age and last used.

### Cancellation and worker loss

If a worker is known dead or gone, acknowledge cancellation with `POST /v1/jobs/{id}/ack-cancel`,
`dispatch ack-cancel <id>`, or MCP `ack_cancel(job_id)`. It is idempotent for an already acknowledged
cancelled job and returns 409 for jobs that are not cancelled; use it only after confirming the old worker is
gone. A fresh live worker is rejected with 409 unless the job is already acknowledged. A worker restart with
an empty `running` list acknowledges cancellation through the normal heartbeat.

Queued work (`where=remote` or a busy pinned host) becomes `pending_sync` when a worker heartbeats so the
client syncs before it runs. Result cache hits are scoped to the repo and bypassed when artifacts are requested;
the tree hash includes staged and untracked content (including ignored untracked files that sync will copy).

Sync excludes generated output and secret files (`build`, `.gradle`, `.gradle-user`, `node_modules`,
`keystore`, `*.jks`, `local.properties`, and root-level `coverage/` unless that directory contains tracked source) but
preserves nested source packages such as `feature/workshifts/coverage`. Git metadata (`.git`) is synced by
default because git-aware validators and build scripts need it; for a linked worktree the client materializes
a standalone git dir (common objects/refs plus that worktree's HEAD/index) and sends it to `workspace/.git`.
Add `.git` to `.dispatchignore` if a repo does not need Git metadata on workers. The tar fallback uses an
explicit member list built with the same exclusions, so git status/diffs, rsync and tar agree.

Add an optional repo-root `.dispatchignore` to exclude more paths from rsync, the tar fallback, and `tree_id`
cache hashing. Rules are one pattern per line; blank lines and `#` comments are ignored; leading/trailing
slashes are optional. A pattern without `/` matches a file or directory name at any depth (`.tool-debug/`,
`*.log`); a pattern containing `/` matches from the repository root (`docs/generated`, `/root.tmp`).
Patterns match per path segment with shell globs (no `!` negation or `**` recursion). Excluded paths do not
affect cached results.

Sync-agent and inline sync clients (`dispatch run`, `prepare`, `retry`) on the same host serialize on a
per-job lock and re-check the job state under that lock, so they never run two rsyncs against one workspace
or post a stale `ready` transition.

Attempt log, finish, service-state, artifact, and local-fallback result/artifact requests carry the lease
`generation`; public job responses include it too. Stale or mismatched generations are rejected with HTTP
409, missing generation is accepted only for legacy generation-1 requests, and local updates use the same
state/generation compare-and-set guard as remote attempts. Attempt mutations and agent output buffers are
serialized so concurrent log chunks, service states, finishes and uploads are not lost.

## Troubleshooting

| Symptom | What to check |
|---|---|
| `401 unauthorized` | Missing/wrong `DISPATCH_TOKEN` or `--token`; the dashboard token is stored in browser localStorage after entry. |
| `dispatch: command not found` | Add `~/.local/bin` to `PATH` or use the venv binary. |
| Worker is `stale` | Its VM/agent stopped or is not heartbeating; start it or use another live worker. |
| Job stays `queued` | A pinned/`--where remote` job is waiting for a busy worker or its pinned worker is draining; auto jobs with no eligible worker run locally. |
| Job stays `pending_sync` | The client cannot reach the worker over SSH, the submitting client exited before syncing (e.g. a dashboard New job/Retry), or `dispatch sync-agent` is not running on the checkout host; start it or sync with `dispatch retry <id>` and check SSH reachability. |
| MCP tools missing or stale | Start a fresh harness session; run `dispatch doctor` and `dispatch-mcp --version`; restart the app/bridge if a bridge predates the installed source. |
| `dispatch-android-sdk:37` not found | Build it with `deploy/Dockerfile.android-sdk37` and load it on every worker (or drop `image` to use the built-in `:36` image with a custom SDK setup). |
| Missing SDK/system dependency inside a job | Do not make the image writable; add an `install` command to the build plan (for example `sdkmanager --install 'platforms;android-37.1'`). The first job builds and caches `dispatch-deps:<hash>` on that worker. |
| Failed job has a hint / `Retry with fix` | Inspect the `failure` block in `dispatch status <id>`, MCP `status`, or the dashboard log panel; run `dispatch retry <id> --fix` to apply suggested install commands (or pass `--install`). |
| `queued` because of worker capabilities | Run `dispatch explain --repo <path>` for per-worker eligibility and image cache status, `dispatch hosts` for agent version/features, and `dispatch doctor` for outdated workers. |
| `Permission denied` inside a job | The synced tree is owned by another uid; re-sync with the current CLI version. |
| Cannot cancel a `local` job in the dashboard | Local jobs run on the requesting device; stop the command there or submit with `--where remote`. |

## Project

### Documentation

| Document | Contents |
|---|---|
| [ONBOARDING.md](ONBOARDING.md) | Zero-to-first-job walkthrough, setup tracks, health checklist, troubleshooting. |
| [docs/how-it-works.md](docs/how-it-works.md) | Diagrams and state reference: placement, lifecycle, heartbeats, sync and caches. |
| [docs/harness-integration.md](docs/harness-integration.md) | DSH / pi / opencode wiring, reload semantics, bridge freshness checks. |
| [docs/versioning.md](docs/versioning.md) | Stable interfaces, SemVer policy and release history notes. |
| [deploy/README.md](deploy/README.md) | Hub, Docker/systemd/native workers, optional Android API-37 image. |
| [docs/macos-native-worker.md](docs/macos-native-worker.md) | Native macOS worker verification notes and limits. |
| [USE-CASES.md](USE-CASES.md) | Supported contract: 93 use cases → the tests proving each. |
| [CHANGELOG.md](CHANGELOG.md) | User-visible release history. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development, tests, docs and release workflow. |
| [SECURITY.md](SECURITY.md) | Vulnerability reporting, deployment security and trust boundaries. |
| [AGENTS.md](AGENTS.md) · [.agents/](.agents/) | Agent rules, skills and commands for coding agents working on this repo. |

### Security

Client endpoints require the bearer token; host endpoints require the per-host token; job containers get no
Docker socket, `--cap-drop ALL`, and only their workspace/cache mounts. Secrets are never synced (`keystore`,
`*.jks`, `local.properties` excluded). State is one SQLite file on the hub; logs are capped at 1 MB and
terminal jobs expire after 7 days. Job containers are `--init`, non-root (`--user <uid>`), `no-new-privileges`,
`--pids-limit 2048`, and labelled for orphan cleanup; workspace removal is confined to the worker's
`workspace_root` (symlink escapes are refused). Native workers have no container isolation. See
[SECURITY.md](SECURITY.md) for deployment guidance and trust boundaries.

### Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest            # full suite; pyproject gate is 95%, current suite is 100%
node tests/dashboard_js_test.mjs      # optional dependency-free dashboard DOM-harness test
python -m build --wheel --sdist       # optional: build release artifacts
```

Maintainers: use [CONTRIBUTING.md](CONTRIBUTING.md) for the release checklist. Releases are tagged
`vX.Y.Z` and published to [GitHub Releases](https://github.com/miomao656/dispatch/releases).

MIT licensed.
