# Deploying dispatch

Dispatch has three roles:

| Role | What it runs | Typical mechanism |
|---|---|---|
| **Hub** | control plane, API, dashboard, SQLite state | a systemd **user** unit on an always-on host |
| **Worker** | agent that heartbeats to the hub and runs jobs | Docker on Linux, or the native backend |
| **Client** | CLI / MCP bridge on a laptop, CI runner or build host | install locally with `bootstrap.sh client` |

Hostnames and addresses below (`hub.example`, `worker-docker`, `worker-native`) are examples — replace them
with your own. The commands are templates; check the paths for your account and OS.

## Hub

```sh
rsync -a --exclude .venv --exclude .git ~/projects/dispatch/ hub.example:~/dispatch/
ssh hub.example 'python3 -m venv ~/dispatch/.venv && ~/dispatch/.venv/bin/pip install -e ~/dispatch'
install -d ~/.config/dispatch ~/.local/state/dispatch
printf 'DISPATCH_TOKEN=%s\n' "$(openssl rand -hex 16)" > ~/.config/dispatch/dispatch.env
chmod 600 ~/.config/dispatch/dispatch.env
scp deploy/dispatch.service hub.example:~/.config/systemd/user/
ssh hub.example 'systemctl --user daemon-reload && systemctl --user enable --now dispatch.service'
```

The service listens on `:8129`. Keep the token file private; clients read it from `~/.config/dispatch/client.env`
or receive the values explicitly.

## Docker worker (Linux)

```sh
rsync -a --exclude .venv --exclude .git ~/projects/dispatch/ worker-docker:~/dispatch/
ssh worker-docker 'cd ~/dispatch && docker build -f Dockerfile.agent -t dispatch-agent:0.6 .'
ssh worker-docker 'docker run -d --name dispatch-agent --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /home/worker/dispatch/ws:/home/worker/dispatch/ws \
  -v /home/worker/dispatch/cache:/home/worker/dispatch/cache \
  --env-file /home/worker/dispatch/agent.env \
  dispatch-agent:0.6 --name worker-docker --server http://hub.example:8129 \
  --slots 3 --uid 1000 \
  --cache-root /home/worker/dispatch/cache --workspace-root /home/worker/dispatch/ws'
```

`agent.env` (mode 600) holds `DISPATCH_URL` and `DISPATCH_HOST_TOKEN`; the agent reads `DISPATCH_HOST_TOKEN`
from its environment, so the token is not in `docker inspect` argv/`ps`.

## systemd worker (Linux, root)

```sh
tar -C ~/projects/dispatch -cf - . | ssh worker-systemd 'mkdir -p /opt/dispatch && tar -xf - -C /opt/dispatch'
ssh worker-systemd 'python3 -m venv /opt/dispatch/.venv && /opt/dispatch/.venv/bin/pip install -e /opt/dispatch'
ssh worker-systemd 'install -d /etc/dispatch /var/lib/dispatch/cache /var/lib/dispatch/ws'
# write /etc/dispatch/agent.env with DISPATCH_URL, DISPATCH_HOST_TOKEN and DISPATCH_SLOTS
scp deploy/dispatch-agent.service worker-systemd:/etc/systemd/system/
ssh worker-systemd 'systemctl daemon-reload && systemctl enable --now dispatch-agent'
```

## Native worker (macOS, Windows/Git Bash)

The native backend runs commands in the synced workspace without Docker. Register the worker with platform
labels (`darwin,macos` on macOS; `windows` on Windows) and start it with `--backend native`; see
[README §Native workers](../README.md#native-workers-macos-linux-windowsgit-bash) for the command and limits.
Install the project toolchains on the worker itself. The backend requires Python 3.9+ and a POSIX `sh`
(on Windows use Git Bash).

## Host cleanup (best practice)

The agent cleans up after every job (see README §Worker cleanup): finished workspaces go immediately, stale
workspaces and orphan `dispatch.managed=1` containers are swept while jobs run, caches are LRU-pruned to
`--cache-max-mb` when idle, and dangling images are pruned hourly. Two things stay manual:

- **Obsolete tagged images** (old `dispatch-agent:<version>`, retired base images). Keep the pre-pull list
  (`engine-ci:1.100.1`, `python:3.14-slim`, `node:24-bookworm`, `ghcr.io/cirruslabs/android-sdk:36`) and the
  current agent image; remove the rest by hand on the host:
  `ssh worker-docker 'docker rmi dispatch-agent:0.1 rust:1.100.1-bookworm'` (never
  `docker image prune -a --force` blindly — it deletes pre-pulls).
- **A one-off workspace/cache check:** `ssh <worker> 'du -sh <workspace_root>/* <cache_root>/*'` — the workspace
  root should be empty between jobs; the cache is capped by the agent.
