<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo-light.svg" alt="dispatch" width="104">
  </picture>
</p>

<h1 align="center">dispatch — agentic task runner manager</h1>

<p align="center"><strong>Queue a build or test from any agent or laptop, run it on a free worker, get the log back.</strong><br>
No inbound ports on workers, warm caches, streamed logs, a dashboard, and an MCP bridge for coding agents.</p>

<p align="center"><a href="https://github.com/miomao656/dispatch/actions/workflows/tests.yml"><img src="https://github.com/miomao656/dispatch/actions/workflows/tests.yml/badge.svg" alt="tests"></a></p>

```bash
dispatch run --repo ~/projects/my-app --image engine-ci:1.100.1 \
  --cache target=rust-target -- 'cargo check --workspace'
```

**New here?** Start with [ONBOARDING.md](ONBOARDING.md) for a five-minute walkthrough. For the mental model
and diagrams of placement and job states, see [How dispatch works](docs/how-it-works.md).

## Quick start

Install one role from a checkout (idempotent and env-driven):

```bash
./bootstrap.sh client    # workstation: CLI wrapper + MCP bridge + agent skill
./bootstrap.sh hub       # always-on host: token file + systemd --user unit on :8129
./bootstrap.sh worker    # build host: systemd unit or restart-always Docker container
./bootstrap.sh status    # what is installed / reachable
```

Or install the client package:

```bash
uv tool install "git+https://github.com/miomao656/dispatch@v2.1.0"
```

`bootstrap.sh client` writes `~/.local/bin/dispatch` and `dispatch-mcp` wrappers that source
`~/.config/dispatch/client.env`; a bare `uv tool install` requires exporting `DISPATCH_URL` and
`DISPATCH_TOKEN` yourself. `DISPATCH_HOST_TOKEN` is the separate worker credential.

Run the first job:

```bash
dispatch hosts                     # live workers should say "ready"; stopped ones are "stale"
dispatch run --repo ~/projects/my-app --image python:3.14-slim -- 'python3 -m pytest -q'
dispatch jobs && dispatch logs <job-id>
```

The same command again replays from the result cache in milliseconds. Use `dispatch validate --repo <path> --wait`
for a plan-driven build with the final log, or see [build plans](#build-plans) below.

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
2. The hub chooses a worker, queues the job, or marks it for local fallback.
3. The client syncs the working tree **directly to the chosen worker** — not through the hub.
4. The worker runs the command, streams logs through the hub, and reports the result.
5. Results are cached by tree, command, image and labels, so the same job can replay instantly.

`--where auto` (the default) runs locally if no compatible live worker can take the job; use `--where remote` to
queue instead. `--host NAME` prefers that worker: a live but busy or draining pin waits in the queue, while a
stale/offline pin falls through to another live worker or local fallback. One repository runs at most once per
worker at a time. See [How dispatch works](docs/how-it-works.md) for placement, lifecycle and state diagrams.

## Running jobs

### From an MCP harness

| harness | config |
|---|---|
| DSH | `mcp-dispatch` in `~/.dsh/cordis.patch.yml` (stdio → `~/.local/bin/dispatch-mcp`); `build-validation` skill installed by `bootstrap.sh client` |
| pi | `pi mcp add dispatch -- ~/.local/bin/dispatch-mcp` |
| opencode | `opencode mcp add dispatch --global -- ~/.local/bin/dispatch-mcp` |
| generic | `{"mcpServers": {"dispatch": {"command": "/path/to/dispatch-mcp"}}}` |

MCP tools are `validate`, `explain`, `submit`, `status`, `jobs`, `logs`, `cancel`, `retry`, `hosts`, `images`
(DSH exposes `mcp__dispatch__*`; pi/opencode use `dispatch_*`). The shortest agent workflow is:

1. `validate(repo_path)` — uses `.dispatch/build.json` schema 2, legacy `.dispatch.toml`, built-in adapters, or
   auto-detection; defaults to `where=remote`, `wait=false`, `timeout=1800`, `needs=["linux"]`.
2. `status(job_id)` returns a compact summary with `placement`, `terminal`, `cancellable` and a `next`
   hint; use `jobs(limit=..., repo=..., repo_path=..., state=..., host=..., since=...)` to recover a job id
   after context loss, and `logs(job_id, tail=...)` to read output.
3. For a custom command or image, use `submit(repo_path, cmd, image, ...)`; `image` may be omitted/`auto`.
   Both `validate` and `submit` default to `wait=false`; pass `wait=true` for a compact final summary on short
   jobs and optionally `wait_seconds` to bound the block. Blocking responses do not inline logs; use `logs`.

The stdio bridge supports both modern MCP (`2026-07-28`: `server/discover`, stateless `_meta`, `resultType`) and
legacy `initialize` clients through `2025-06-18`. Failed tool calls set MCP `isError` in addition to their JSON
status payload. Job summaries carry `repo_path` so two checkouts with the same basename are distinguishable.

`explain(repo_path)` shows the resolved plan without submitting. `hosts` shows ready, draining and stale workers;
`images` lists built-in image defaults. The MCP server instructions and `build-validation` skill tell agents to
prefer dispatch for Linux-capable builds/tests instead of local `cargo`/`pytest` commands. Per-harness wiring and
reload semantics are in [docs/harness-integration.md](docs/harness-integration.md).

### Build plans

Prefer `.dispatch/build.json` (schema 2; JSON) in the repository. It supports `adapter` (built-in:
`cargo`, `pytest`, `node`, `gradle`), `cmd`, `setup` (shell commands before `cmd`), `workdir` (relative and
confined to the repo), `cache`, `artifacts`, `test_summary`, `needs`, `timeout_s`, `cpus`, `memory_mb`, `host`
and `where`:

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

The legacy flat-TOML profile remains supported (no dependency):

```toml
image = "engine-ci:1.100.1"
cmd = ["cargo", "test", "--workspace"]
cache = ["target=rust-target"]   # converted to [{path: "target", key: "rust-target"}]
setup = ["echo preparing"]
workdir = "crates/app"
where = "remote"
timeout_s = 1800
```

Without a plan, detection covers Cargo (`engine-ci:1.100.1`), Gradle (`ghcr.io/cirruslabs/android-sdk:36`),
pytest/Python (`python:3.14-slim`) and npm/Node (`node:24-bookworm`). Explicit CLI/MCP overrides win. CLI
parity: `dispatch explain --repo <path>`, `dispatch validate --repo <path>` (`--wait` for the final log) and
`dispatch images`.

## Operating dispatch

### Dashboard, metrics and recovery

The dashboard is `http://<hub>:8129/` (paste the client token). It shows job progress (queued → syncing → ready →
running/local → done; lifecycle, not build percentage), elapsed time, logs, cancel/retry, host drain and host
settings. Hosts list their **local/remote scope and OS type**; the job host column uses `remote (Linux)`-style
labels for remote workers and `local (macOS)`-style labels for local fallback. A worker that misses its heartbeat is shown as `stale` and is skipped by placement. A `local` job runs
on the requesting device and cannot be cancelled from the hub; stop it there, or use `--where remote` when a job
must be cancellable.

`dispatch metrics` emits Prometheus text; `dispatch host-rotate <name>` and `dispatch host-remove <name>` manage
workers. If a worker dies with a job running, dispatch reroutes it to another live worker (the client re-syncs
and continues) or, for auto jobs with no replacement, converts it to local execution; a second loss fails it.
Queued work (`where=remote` or a busy pinned host) becomes `pending_sync` when a worker heartbeats so the client
still syncs before it runs. Result cache hits are scoped to the repo and bypassed when artifacts are requested;
the tree hash includes staged and untracked content. A worker is eligible for placement only after its first
heartbeat.

### Artifacts, timings and limits

`--artifact 'junit.xml'` (repeatable; relative globs and directories allowed) returns matching workspace files as
one `tar.gz` per job. JUnit XML inside is summarized (`passed/tests`, failures/errors/skipped, failed case names)
on the dashboard and job API; `GET /v1/jobs/{id}/artifact` downloads it. Bundles are capped at 25 MiB, stored
under `artifact_root`, and removed with retention or retry. Local-fallback jobs upload through the same store.

`--idempotency-key KEY` deduplicates submits. `--cpus` and `--memory-mb` apply Docker limits; local fallback
honors `--timeout` (exit 124 on expiry). `DISPATCH_LOCAL_SLOTS` (default 1) and `DISPATCH_LOCAL_LOCK_DIR` cap
concurrent local-fallback runs across processes. Job responses include `timings` (`synced_at`, `started_at`,
`finished_at`, `wait_seconds`, `run_seconds`); `/v1/metrics` adds wait/run sums, cache-hit count and artifact
bytes.

### Hosts, SSH and native workers

The dashboard **Host settings** form and `POST`/`PATCH /v1/hosts` manage name, SSH target, labels, slots, uid
and workspace root; host actions edit, drain/undrain, rotate a token or remove. The SSH target (`ssh_host`) is
used by the client to sync the tree: hostname, DNS name or IP, or `user@host`; `dispatch host-add --ssh-host`
sets it at creation. Jobs carry it as `ssh_host`; old rows migrate to their host name.

A native worker runs `dispatch-agent --backend native` (no Docker). On macOS use labels `darwin,macos`; on
Windows use Git Bash and label `windows`. Jobs requesting a native-only label route to a live matching worker;
with none registered, `where=auto` falls back locally and `where=remote` queues. Native workers ignore `image`
and Docker CPU/memory limits; install project toolchains (Xcode, Rust, etc.) on the worker itself. They require
Python 3.9+ and a POSIX `sh` (Git Bash on Windows) and have no container isolation. See
[docs/macos-native-worker.md](docs/macos-native-worker.md) for macOS verification notes and limits.

```sh
dispatch host-add mac-runner --slots 1 --labels darwin,macos \
  --ssh-host user@worker.example --workspace-root /Users/you/dispatch/ws --uid 501
dispatch-agent --backend native --name mac-runner \
  --server http://<hub>:8129 --token "$DISPATCH_HOST_TOKEN" \
  --slots 1 --labels darwin,macos \
  --cache-root /Users/you/dispatch/cache --workspace-root /Users/you/dispatch/ws
```

### Worker cleanup

The agent cleans up after every build; no cron or manual sweep is needed for normal operation:

- **Finished workspaces are removed immediately** when the attempt is reported (success, failure, timeout,
  cancel). Source is re-synced per job and caches live under `cache_root`; the `--workspace-ttl` (default 1800 s)
  sweep is only the crash fallback and spares active workspaces.
- **Orphan containers** carry `dispatch.managed=1` and `dispatch.job=<id>` labels plus `--init`; a container
  whose job is no longer running (agent crash, cancel race) is killed and force-removed on housekeeping.
  Timeouts and a broken log pipe also kill and `docker rm -f` the container, with a client-side fallback.
- **Caches** (`cache_root`, e.g. Cargo target/registry) are LRU-pruned to `--cache-max-mb` (default 4096) only
  while the worker is idle — never while a job may hold a cache mount.
- **Native workers** perform the same workspace/cache cleanup and skip all Docker sweeps; timeout/cancel kills
  the job process group.
- **Dangling untagged images** are pruned at most once per hour while idle (`image_prune_interval`, 3600 s).
  Tagged pre-pull images are never removed automatically; prune obsolete tagged images by hand (`docker image
  prune -a` or `docker rmi <tag>`), keeping the pre-pull list (`engine-ci:1.100.1`, `python:3.14-slim`,
  `node:24-bookworm`, `ghcr.io/cirruslabs/android-sdk:36`) and the current `dispatch-agent:<version>`.

## Project

### Documentation

| doc | contents |
|---|---|
| [ONBOARDING.md](ONBOARDING.md) | five-minute paths: use the hub, run a control plane, add a worker, wire an agent |
| [docs/how-it-works.md](docs/how-it-works.md) | diagrams and explained states: placement, job lifecycle, heartbeats |
| [docs/harness-integration.md](docs/harness-integration.md) | per-harness wiring, reload semantics and agent guidance |
| [docs/harness-ux-research.md](docs/harness-ux-research.md) | research: simpler MCP and session flows for coding agents |
| [USE-CASES.md](USE-CASES.md) | supported contract: 63 use cases → the test proving each |
| [docs/versioning.md](docs/versioning.md) | stable interfaces, SemVer and deprecation policy |
| [CHANGELOG.md](CHANGELOG.md) | release history of user-visible changes |
| [deploy/README.md](deploy/README.md) | generic hub, Docker, systemd and native worker deployment templates |
| [CONTRIBUTING.md](CONTRIBUTING.md) | local development, tests and contribution workflow |
| [SECURITY.md](SECURITY.md) | vulnerability reporting and deployment security notes |
| [AGENTS.md](AGENTS.md), [.agents/](.agents/) | rules and playbooks for coding agents in this repo |

### Security

Client endpoints need the bearer token; host endpoints need the per-host token; job containers get no Docker
socket, `--cap-drop ALL`, and only their workspace/cache mounts. Secrets are never synced (`keystore`, `*.jks`,
`local.properties` excluded). State is one SQLite file on the hub; logs are capped at 1 MB and terminal jobs
expire after 7 days. Job containers are `--init`, non-root (`--user <uid>`), `no-new-privileges`, `--pids-limit
2048`, and labelled for orphan cleanup; workspace removal is confined to the worker's `workspace_root` (symlink
escapes are refused). See [SECURITY.md](SECURITY.md) for deployment guidance.

### Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest        # full test suite + coverage gate (currently 100 %)
```

MIT licensed.
