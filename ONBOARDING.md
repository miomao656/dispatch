# Onboarding — from zero to a running job

`dispatch` runs build/test jobs on the configured workers and returns the log. There are three tracks; pick the
one that matches what you need. Every command below is copy-pasteable.

```mermaid
flowchart TD
  Q{What do you want to do?}
  Q -->|run a job on the existing hub| A[Track A<br/>use the hub]
  Q -->|run my own control plane| B[Track B<br/>set up a hub + worker]
  Q -->|let a coding agent submit jobs| C[Track C<br/>wire an MCP harness]
```

The [diagrams and state guide](docs/how-it-works.md) explains the moving parts and every job state.

## Track A — use the existing hub (no server to run)

You need: the hub URL (`http://hub.example:8129`) and a **client token** (ask the operator or read the dashboard
env file on the hub).

```sh
# 1. install the CLI + MCP bridge (pick one)
uv tool install "git+https://github.com/miomao656/dispatch@v1.0.0"
# or from a checkout:  ./bootstrap.sh client

# 2. point it at the hub
export DISPATCH_URL=http://hub.example:8129
export DISPATCH_TOKEN=<client-token>          # the CLI also accepts --url/--token
# bootstrap writes these to ~/.config/dispatch/client.env for the MCP bridge

# 3. is anything alive?
dispatch hosts                                # live workers say "ready"; stale means no recent heartbeat

# 4. run your first job
dispatch run --repo ~/projects/my-app --image python:3.14-slim -- 'python3 -m pytest -q'

# 5. read a past job
dispatch jobs
dispatch logs <job-id>
```

Takes about a minute. Nothing is built or installed on the workers by you.

## Track B — run your own control plane

You need: a box that stays on (the hub role), and at least one build host (the worker role).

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

Verify: `dispatch hosts` lists the worker as `ready`, then run the Track A step 4 first job.

## Track C — wire an agent harness (MCP)

The bridge is one stdio process (`~/.local/bin/dispatch-mcp`) that reads `~/.config/dispatch/client.env`.
Tools appear as `submit / status / cancel / retry / hosts`.

| harness | command |
|---|---|
| DSH | add `mcp-dispatch` to `~/.dsh/cordis.patch.yml` (stdio → `~/.local/bin/dispatch-mcp`); the `build-validation` skill is installed by `bootstrap.sh client` |
| pi | `pi mcp add dispatch -- ~/.local/bin/dispatch-mcp` |
| opencode | `opencode mcp add dispatch --global -- ~/.local/bin/dispatch-mcp` |
| anything else | `{"mcpServers": {"dispatch": {"command": "/Users/<you>/.local/bin/dispatch-mcp"}}}` |

Restart a harness session after changing its MCP config; sessions started before the mount keep their old tool list.

## Verify checklist

| check | expected |
|---|---|
| `curl -s $DISPATCH_URL/healthz` | `{"ok": true, "version": "1.0.0"}` |
| `dispatch hosts` | live workers `ready`; a stopped worker is `stale` (not eligible for placement) |
| first job | `exit=0 state=done`, log printed, `cache_hit=False` |
| second identical job | `cache_hit=True` and near-instant |
| dashboard | `http://<hub>:8129/` loads; paste the client token to see data |

## Troubleshooting

| symptom | fix |
|---|---|
| `401 unauthorized` | wrong/missing client token (`DISPATCH_TOKEN` or `--token`) |
| `dispatch: command not found` | `~/.local/bin` is not on `PATH`; add it or use the venv binary |
| a worker says `stale` | its VM/agent is stopped or not heartbeating; start it or use another live worker |
| job stuck in `queued` | a pinned/`--where remote` job is waiting for a busy worker, or the pinned worker is draining. Auto jobs with no eligible worker run locally instead. |
| job stuck in `pending_sync` | the CLI/bridge could not reach the worker over ssh; run `dispatch run` again verbosely |
| I can't cancel a `local` job in the dashboard | `local` runs on the requesting device; stop it there. Use `--where remote` when you need hub-managed cancellation. |
| `Permission denied` inside a job | the synced tree is owned by another uid — sync again with this CLI version |
| MCP tools missing in a harness | restart the harness session, then re-check `pi mcp list` / `opencode mcp list` |

## What happens during a job

1. The client hashes the tree and submits a job spec to the hub.
2. The hub places it on an eligible worker, queues it, or falls back to local execution.
3. The client syncs the tree **straight to the worker** (never through the hub).
4. The worker leases the job, runs it, streams the log back, and reports the result.
5. The result is cached by tree/command/image/labels — the same job again returns instantly.

See [How dispatch works](docs/how-it-works.md) for placement and lifecycle diagrams and the full state guide.
