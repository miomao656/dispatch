# Onboarding — from zero to a running job

`dispatch` runs build and test jobs on worker hosts and returns the log. Pick the track that matches what you
need; every command is copy-pasteable.

```mermaid
flowchart TD
  Q{What do you want to do?}
  Q -->|run a job on the existing hub| A[Track A<br/>use the hub]
  Q -->|run my own control plane| B[Track B<br/>set up a hub + worker]
  Q -->|let a coding agent submit jobs| C[Track C<br/>wire an MCP harness]
```

The [diagrams and state guide](docs/how-it-works.md) explains placement, job states, sync and caches.

## Track A — use the existing hub

You need the hub URL (`http://hub.example:8129`) and a **client token** (ask the operator or read
`~/.config/dispatch/client.env` on a configured client).

```sh
# 1. install the client CLI + MCP bridge (pick one)
uv tool install "git+https://github.com/miomao656/dispatch@v2.6.0"
# or from a checkout:  ./bootstrap.sh client

# 2. point it at the hub
export DISPATCH_URL=http://hub.example:8129
export DISPATCH_TOKEN=<client-token>          # the CLI also accepts --url/--token
# bootstrap writes these to ~/.config/dispatch/client.env for the MCP bridge

# 3. check versions and workers
dispatch --version
dispatch doctor                               # local/hub versions match; no stale MCP bridges
dispatch hosts                                # live workers say "ready"; stale = no recent heartbeat

# 4. run your first job
dispatch run --repo ~/projects/my-app --image python:3.14-slim -- 'python3 -m pytest -q'

# 5. read the result later
dispatch jobs
dispatch logs <job-id>
```

Nothing is built or installed on the workers by you. If the project has a `.dispatch/build.json`, use
`dispatch validate --repo <path>` instead of specifying image and command.

## Track B — run your own control plane

You need an always-on host (the **hub**) and at least one build host (the **worker**).

```sh
# on the always-on box
export DISPATCH_TOKEN=$(openssl rand -hex 16)
./bootstrap.sh hub                     # venv + token file + systemd --user unit on :8129

# from your workstation
export DISPATCH_TOKEN=<the same token>
export DISPATCH_URL=http://<hub>:8129
./bootstrap.sh client
dispatch host-add worker-c --slots 3 --labels linux --uid 1000     # prints the HOST token once

# on the build host (root → systemd unit; non-root + docker → restart-always container)
export DISPATCH_URL=http://<hub>:8129
export DISPATCH_HOST_TOKEN=<host-token>
./bootstrap.sh worker
```

Verify with `dispatch hosts` (the worker should be `ready`), then run Track A step 4. See
[deploy/README.md](deploy/README.md) for container, systemd and native-worker templates, worker cache limits,
and the optional Android API-37 image.

## Track C — wire an agent harness (MCP)

The bridge is one stdio process (`~/.local/bin/dispatch-mcp`) that reads `~/.config/dispatch/client.env`.
Tools exposed: `validate`, `explain`, `submit`, `status`, `jobs`, `logs`, `cancel`, `retry`, `ack_cancel`,
`hosts`, `images`.

| Harness | Command |
|---|---|
| DSH | Add `mcp-dispatch` to `~/.dsh/cordis.patch.yml` (stdio → `~/.local/bin/dispatch-mcp`); `bootstrap.sh client` installs the `build-validation` skill |
| pi | `pi mcp add dispatch -- ~/.local/bin/dispatch-mcp` |
| opencode | `opencode mcp add dispatch --global -- ~/.local/bin/dispatch-mcp` |
| anything else | `{"mcpServers": {"dispatch": {"command": "/Users/<you>/.local/bin/dispatch-mcp"}}}` |

Start a **fresh harness session** after changing MCP config; sessions that started before the mount keep
their old tool list. Verify the bridge with `dispatch-mcp --version` and `dispatch doctor`; see
[docs/harness-integration.md](docs/harness-integration.md) for DSH/pi/opencode reload details.

Blocking MCP calls (`wait=true`) wait up to 25 seconds and then return the job id to poll while sync/local work
continues in a detached helper; default `wait=false` is the normal agent workflow.

## What happens during a job

1. The client hashes the tree and submits a job spec to the hub.
2. The hub places it on an eligible worker, queues it, or falls back to local execution.
3. The client syncs the tree **straight to the worker** (never through the hub).
4. The worker leases the job, runs it, streams the log through the hub, and reports the result.
5. The result is cached by tree/command/image/labels/env/services/caches/resources — an identical job replays
   instantly.

See [How dispatch works](docs/how-it-works.md) for placement and lifecycle diagrams and the full state guide.

## Verify checklist

| Check | Expected |
|---|---|
| `curl -s $DISPATCH_URL/healthz` | `{"ok": true, "version": "2.6.0"}` |
| `dispatch --version` / `dispatch-mcp --version` | `2.6.0` |
| `dispatch doctor` | exit 0; `hub_matches: true`; `stale_bridges: []`; no `worker_warnings` |
| `dispatch hosts` | live workers `ready`; a stopped worker is `stale` (not eligible) |
| First job | `exit=0 state=done`, log readable with `dispatch logs`, `cache_hit=False` |
| Identical job again | `cache_hit=True`, near-instant |
| Dashboard | `http://<hub>:8129/` loads; paste the client token; Job log / events is at the top |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `401 unauthorized` | Wrong/missing client token (`DISPATCH_TOKEN` or `--token`). |
| `dispatch: command not found` | `~/.local/bin` is not on `PATH`; add it or use the venv binary. |
| `dispatch doctor` says stale bridge / MCP tools missing | Restart the harness app or open a fresh session; verify `dispatch-mcp --version` and `dispatch doctor`. A long-lived bridge keeps the code it started with. |
| Worker says `stale` | Its VM/agent is stopped or not heartbeating; start it or use another live worker. |
| Job stuck in `queued` | A pinned/`--where remote` job is waiting for a busy worker, or the pinned worker is draining. Auto jobs with no eligible worker run locally instead. |
| Job stuck in `pending_sync` | The CLI/bridge could not reach the worker over SSH; check SSH reachability and run again. |
| I can't cancel a `local` job in the dashboard | `local` runs on the requesting device; stop it there. Use `--where remote` when you need hub-managed cancellation. |
| `Permission denied` inside a job | The synced tree is owned by another uid — sync again with the current CLI version. |
| `dispatch-android-sdk:37` not found | Build it from `deploy/Dockerfile.android-sdk37` and load it on the worker; or use the default `:36` image and declare the needed SDK packages with the plan's `install` field. |
| SDK/system package missing inside a job (for example `platforms;android-37.1`) | Add an `install` command to `.dispatch/build.json` (for example `sdkmanager --install 'platforms;android-37.1'`); the worker bakes and caches a `dispatch-deps:<hash>` image on first use. `setup` runs unprivileged and cannot write root-owned SDK directories. |
| A job failed and you want the suggested fix | Read the `failure` block (`dispatch status <id>`, MCP `status`, or the dashboard log panel hint); run `dispatch retry <id> --fix` to apply suggested `install` commands, or pass `--install CMD`. |
| `dispatch doctor` reports `worker_warnings` | Upgrade the worker agent (`dispatch-agent:<version>` image on Docker workers; Python wheel/venv on native workers) so its version/features match the hub (`install` support is required for install jobs). |
| Dashboard **New job**/Retry stays `pending_sync` | Run `dispatch sync-agent` on the host with the checkout (optionally `--root DIR`), or retry from that checkout with `dispatch retry <id>` which syncs inline. |
| Dashboard **New job** preview says no eligible worker | Check `dispatch hosts` and `dispatch explain --repo PATH`: needs labels, Docker backend, agent `install` support, and image presence are reported per worker. |

## Where to go next

- [README.md](README.md) — full command, build-plan, cache and operator reference.
- [docs/how-it-works.md](docs/how-it-works.md) — placement, lifecycle and state reference.
- [docs/harness-integration.md](docs/harness-integration.md) — harness wiring and reloads.
- [deploy/README.md](deploy/README.md) — hub, worker and optional Android image deployment.
- [USE-CASES.md](USE-CASES.md) — supported behavior and its tests.
