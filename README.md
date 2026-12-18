<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo-light.svg" alt="dispatch" width="104">
  </picture>
</p>

# dispatch — agentic task runner manager

**Queue a build or test from any agent or laptop, run it on the first free Linux worker, get the log back.**
No inbound ports on workers, warm caches, streamed logs, a dashboard, and an MCP bridge for coding agents.

```bash
dispatch run --repo ~/projects/engine --image engine-ci:1.100.1 \
  --cache target=rust-target -- 'cargo check --workspace'
```

`--host worker-c` prefers one worker while it is healthy (a busy or draining worker still queues the job). If
the pinned worker is stale/offline, dispatch falls through to a live worker; when no worker can take an auto
job now (down, busy/full, draining or label-incompatible), it runs on the requesting device. Use
`--where remote` to force queueing instead of local fallback.

**New here?** Start with [ONBOARDING.md](ONBOARDING.md) for a five-minute walkthrough. For the mental model
and diagrams of placement and job states, see [How dispatch works](docs/how-it-works.md).

[![tests](https://github.com/miomao656/dispatch/actions/workflows/tests.yml/badge.svg)](https://github.com/miomao656/dispatch/actions/workflows/tests.yml)

## How dispatch works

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
2. The hub chooses a worker, or queues the job, or marks it for local fallback.
3. The client syncs the working tree **directly to the chosen worker** — not through the hub.
4. The worker runs the command, streams logs through the hub, and reports the result.
5. Results are cached by tree, command, image and labels, so the same job can replay instantly.

The [diagrams and state reference](docs/how-it-works.md) explain placement rules, the full job lifecycle,
and what `running`, `local` and `stale` mean in the UI.

## Install

One command per role, from a checkout (idempotent, env-driven):

```bash
./bootstrap.sh client    # workstation: CLI wrapper (sources client.env) + MCP bridge + agent skill
./bootstrap.sh hub       # always-on box: token file + systemd --user unit on :8129
./bootstrap.sh worker    # build host: systemd unit (root) or restart-always docker container
./bootstrap.sh status    # what is installed / reachable
```

Or install the package (client only):

```bash
uv tool install "git+https://github.com/miomao656/dispatch@v1.0.0"
```

`bootstrap.sh client` writes `~/.local/bin/dispatch` as a wrapper that sources
`~/.config/dispatch/client.env`, so plain `dispatch` commands work without exporting the token. A bare
`uv tool install` does not write that wrapper; export `DISPATCH_URL` and `DISPATCH_TOKEN` in that case.

`DISPATCH_TOKEN` (client/hub) and `DISPATCH_HOST_TOKEN` (worker) come from the hub or from `dispatch host-add`.

## First job

```bash
dispatch hosts                                    # workers should be "ready"
dispatch run --repo ~/projects/kb-mcp --image python:3.14-slim -- 'python3 -m pytest -q'
dispatch jobs && dispatch logs <job-id>
```

With the `bootstrap.sh client` wrapper, `dispatch` loads `DISPATCH_URL`/`DISPATCH_TOKEN` from
`~/.config/dispatch/client.env`. For a bare `uv tool install`, export
`DISPATCH_URL=http://<hub>:8129 DISPATCH_TOKEN=<client-token>` first.

The same command again replays from the result cache in milliseconds.

## Who, what, where

| | | |
|---|---|---|
| **who** | agent (MCP), human (CLI/dashboard), CI (exit code) | on your workstation |
| **what** | control plane (queue/placement/leases/API), worker agents, CLI, MCP bridge | Python, stdlib only |
| **where** | hub `:8129` (SQLite), Linux workers run jobs in hardened containers (`--cap-drop ALL`); optional `--backend native` macOS worker runs commands directly on a Mac | workers only heartbeat out |

Flow: submit → place → **client syncs the tree straight to the worker** → worker leases and runs it → logs stream back
→ result cached by tree/cmd/image/labels. One running job per `(host, repo)`; long jobs renew their lease on heartbeat.

## Use it from an agent

| harness | config |
|---|---|
| DSH | `mcp-dispatch` in `~/.dsh/cordis.patch.yml` (stdio → `~/.local/bin/dispatch-mcp`); `build-validation` skill installed by `bootstrap.sh client` |
| pi | `pi mcp add dispatch -- ~/.local/bin/dispatch-mcp` |
| opencode | `opencode mcp add dispatch --global -- ~/.local/bin/dispatch-mcp` |
| generic | `{"mcpServers": {"dispatch": {"command": "/path/to/dispatch-mcp"}}}` |

Tools: `submit`, `validate`, `explain`, `status`, `cancel`, `retry`, `hosts`, `images`; DSH exposes them as
`mcp__dispatch__*`, pi/opencode as `dispatch_*`. The MCP server sends instructions telling agents to prefer
`validate(repo_path)` over local builds; `.dispatch/build.json`, `.dispatch.toml`, built-in adapters, or
auto-detection supplies the image, command, cache and defaults. `validate` defaults to `where=remote` and
`wait=false` (poll `status`); `explain(repo_path)` prints the resolved plan/provenance without submitting;
`submit` keeps the
low-level custom-command API and accepts `wait=false`. Images can be omitted/`auto`; `images` lists the
defaults. The always-on AGENTS block requires dispatch for Linux-capable builds/tests and points to the
`build-validation` skill for the full workflow.

### Repo build plans (`.dispatch/build.json` or `.dispatch.toml`)

Prefer `.dispatch/build.json` (schema 2; JSON). It supports `adapter` (built-ins: `cargo`, `pytest`, `node`,
`gradle`), `cmd`, `setup` (shell commands run before `cmd`), `workdir` (relative, stays inside repo), `cache`,
`artifacts`, `test_summary` metadata, `needs`, `timeout_s`, `cpus`, `memory_mb`, `host`, `where`. Example:

```json
{
  "schema": 2,
  "adapter": "cargo",
  "workdir": "crates/engine",
  "setup": ["echo preparing"],
  "cmd": ["cargo", "test", "--workspace"],
  "cache": ["target=rust-target"],
  "artifacts": ["junit.xml"],
  "test_summary": "junit",
  "needs": ["linux"],
  "timeout_s": 1800
}
```

The legacy/profiled `.dispatch.toml` remains supported as a flat TOML subset (no dependency):

```toml
image = "engine-ci:1.100.1"
cmd = ["cargo", "test", "--workspace"]
cache = ["target=rust-target"]   # converted to [{path: "target", key: "rust-target"}]
setup = ["echo preparing"]
workdir = "crates/engine"
where = "remote"
timeout_s = 1800
```

Supported keys: `schema` (2 for new plans), `adapter`, `image`, `cmd`, `cache`, `setup`, `workdir`, `where`,
`timeout_s`, `cpus`, `memory_mb`, `artifacts`, `needs`, `host`, `test_summary`. Without a plan, `validate`
detects Cargo (engine-ci), Gradle (Android image), pytest/Python (python:3.14-slim), and npm/Node
(node:24-bookworm). Explicit `cmd`/`image`/`where`/`host`/`timeout_s`/`caches`/`cpus`/`memory_mb`/`artifacts`
arguments override the profile. CLI parity: `dispatch explain --repo <path>`, `dispatch validate --repo <path>`
(`--wait` for final job/log), `dispatch images`.

## Ops

Dashboard: `http://<hub>:8129/` (paste the client token) — jobs with pipeline progress (queued → syncing → ready
→ running/local → done; not build completion), live elapsed time, added/elapsed sorting, logs, cancel/retry,
host drain, add-host. A worker that misses its heartbeat is shown as `stale`; jobs never route to stale
workers. A `local` job runs on the requesting device and cannot be cancelled from the hub.
`dispatch metrics` (Prometheus text), `dispatch host-rotate <name>`, `dispatch host-remove <name>`.

### Artifacts, timings and limits

Pass `--artifact 'junit.xml'` (repeatable; relative globs, directories allowed) to return matching workspace
files as a single `tar.gz` per job. Any JUnit XML inside is summarized (`passed/tests`, failures/errors/skipped,
failed case names) on the dashboard and job API; `GET /v1/jobs/{id}/artifact` downloads the bundle. Artifacts
are capped at 25 MiB, stored once per job under `artifact_root`, and removed with job retention and on retry.
Local-fallback jobs upload artifacts through the same store.

`--idempotency-key KEY` deduplicates submits (a repeat returns the existing job). `--cpus` and `--memory-mb`
apply Docker limits to the job container. Local fallback now honors `--timeout` (exit 124 on expiry).
`DISPATCH_LOCAL_SLOTS` (default 1) and `DISPATCH_LOCAL_LOCK_DIR` cap concurrent local-fallback runs across
processes; a busy slot also reports exit 124.
Job responses include phase `timings` (`synced_at`, `started_at`, `finished_at`, `wait_seconds`, `run_seconds`);
`/v1/metrics` adds wait/run sums, cache-hit count and artifact bytes.

If a worker dies with a job running, dispatch reroutes the job to another live worker (the client re-syncs
and continues) or, for auto jobs with no replacement, converts it to local execution; a second loss fails it.
Queued work (`where=remote` or a busy pinned host) stays `queued` until a worker heartbeats, then becomes
`pending_sync` so the client still syncs before it runs. Result cache hits are scoped to the repo and bypassed
when artifacts are requested; the tree hash includes staged and untracked content. A worker is only placement-
eligible after its first heartbeat.

### Hosts and SSH settings

The dashboard **Host settings** form (and `POST`/`PATCH /v1/hosts`) manages name, SSH target, labels, slots, uid
and workspace root; it can edit, drain/undrain, rotate a token, or remove a host. The SSH target (`ssh_host`)
is used by the dispatch client to sync the tree: it may be a hostname, a DNS name or IP, or
`user@host` (e.g. `user@worker.example`). `dispatch host-add --ssh-host ...` sets it at creation. Jobs carry the
target as `ssh_host`; old rows are migrated to their host name.

### Native workers (macOS, Linux, Windows/Git Bash)

A native worker runs the agent with `--backend native` (no Docker required). On macOS it registers with
`--labels darwin,macos`; on Windows use Git Bash and `--labels windows`. Jobs requesting a native-only label
such as `needs:["darwin"]` route to a live matching worker; if none is registered (or `where=auto` cannot
find one) they fall back to local execution. Use `where=remote` to queue instead. `image` is accepted but
ignored by the native backend.

```sh
dispatch host-add mac-runner --slots 1 --labels darwin,macos \
  --ssh-host user@worker.example --workspace-root /Users/you/dispatch/ws --uid 501
dispatch-agent --backend native --name mac-runner \
  --server http://<hub>:8129 --token "$DISPATCH_HOST_TOKEN" \
  --slots 1 --labels darwin,macos \
  --cache-root /Users/you/dispatch/cache --workspace-root /Users/you/dispatch/ws
```

The native backend runs `sh -c <cmd>` in the synced workspace, streams logs, supports timeout/cancel,
uploads artifacts and removes finished workspaces. Cache entries are symlinked to persistent cache
directories; `cpus`/`memory_mb` limits and Docker image selection do not apply. Install project
toolchains (Xcode, Rust, etc.) on the worker itself; the agent only requires Python 3.9+ and a POSIX `sh`
(on Windows, use Git Bash). On Windows, container isolation is not available.
See [docs/macos-native-worker.md](docs/macos-native-worker.md) for verified findings and limits: Intel
macOS cannot run arm64-only prebuilt dependencies (e.g. `ort-sys`/ONNX Runtime), full Xcode/iOS needs Xcode,
and no GPU passthrough means no Metal acceleration.

### Worker cleanup (build-runner hygiene)

The worker agent cleans up after every build; no cron or manual sweep is needed for normal operation:

- **Finished workspaces are removed immediately** when the attempt is reported (success, failure, timeout,
  cancel). Source is re-synced per job and caches live under `cache_root`, so nothing is lost; the
  `--workspace-ttl` (default **1800 s**) sweep is only the crash fallback and runs even while other jobs
  are running, always sparing active workspaces.
- **Orphan containers** carry `dispatch.managed=1` / `dispatch.job=<id>` labels plus `--init`; a container
  whose job is no longer running (agent crash, cancel race) is killed + force-removed on housekeeping.
  Timeouts and a broken log pipe also kill + `docker rm -f` the container, with a client-side fallback.
- **Caches** (`cache_root`, e.g. Cargo target/registry) are pruned LRU to `--cache-max-mb` (default 4096)
  only while the worker is idle — never while a job may hold a cache mount.
- **Native workers** perform the same workspace/cache cleanup and skip all Docker sweeps; their
  timeouts/cancels kill the job process group.
- **Dangling (untagged) images** are pruned at most once per hour while idle
  (`image_prune_interval`, 3600 s). **Tagged pre-pull images are never removed automatically** — prune
  obsolete tagged images by hand on the host (`docker image prune -a` or `docker rmi <tag>`), keeping the
  pre-pull list (`engine-ci:1.100.1`, `python:3.14-slim`, `node:24-bookworm`,
  `ghcr.io/cirruslabs/android-sdk:36`) and the current `dispatch-agent:<version>` image.

## Docs

| doc | contents |
|---|---|
| [ONBOARDING.md](ONBOARDING.md) | five-minute paths: use the hub, run a control plane, add a worker, wire an agent |
| [docs/how-it-works.md](docs/how-it-works.md) | diagrams and explained states: placement, job lifecycle, heartbeats |
| [USE-CASES.md](USE-CASES.md) | supported contract: 59 use cases → the test proving each |
| [docs/harness-integration.md](docs/harness-integration.md) | per-harness wiring + reload semantics |
| [docs/versioning.md](docs/versioning.md) | stable interfaces, SemVer and deprecation policy |
| [CHANGELOG.md](CHANGELOG.md) | release history of user-visible changes |
| [deploy/README.md](deploy/README.md) | host-by-host deployment matrix and units |
| [CONTRIBUTING.md](CONTRIBUTING.md) | local development, tests and contribution workflow |
| [SECURITY.md](SECURITY.md) | vulnerability reporting and deployment security notes |
| [AGENTS.md](AGENTS.md), [.agents/](.agents/) | rules and playbooks for coding agents in this repo |

## Security

Client endpoints need the bearer token; host endpoints need the per-host token; job containers get no docker socket,
`--cap-drop ALL`, and only their workspace/cache mounts. Secrets are never synced (`keystore`, `*.jks`,
`local.properties` excluded). State is one SQLite file on the hub; logs are capped at 1 MB and terminal jobs expire
after 7 days. Job containers are `--init`, non-root (`--user <uid>`), `no-new-privileges`, `--pids-limit 2048`,
and labelled for orphan cleanup; workspace removal is confined to the worker's `workspace_root` (symlink escapes
are refused).

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest        # full test suite + coverage gate (currently 100 %)
```

MIT licensed.
