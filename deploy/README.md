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
ssh worker-docker 'cd ~/dispatch && docker build -f Dockerfile.agent -t dispatch-agent:2.6.0 .'
ssh worker-docker 'docker run -d --name dispatch-agent --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /home/worker/dispatch/ws:/home/worker/dispatch/ws \
  -v /home/worker/dispatch/cache:/home/worker/dispatch/cache \
  --env-file /home/worker/dispatch/agent.env \
  dispatch-agent:2.6.0 --name worker-docker --server http://hub.example:8129 \
  --slots 3 --uid 1000 \
  --cache-root /home/worker/dispatch/cache --workspace-root /home/worker/dispatch/ws'
```

`agent.env` (mode 600) holds `DISPATCH_URL` and `DISPATCH_HOST_TOKEN`; the agent reads `DISPATCH_HOST_TOKEN`
from its environment, so the token is not in `docker inspect` argv/`ps`.

The agent image tag should match the dispatch release you are deploying. The agent code itself changes rarely;
worker-only fixes can also be applied by recreating the container with the same image and args. Release 2.5.0
adds cached dependency-image builds (`install` in the build plan), so workers need an agent image built from
2.5.0 or later to run plans that declare it. Release 2.6.0 adds heartbeat inventory (agent version, features,
disk/cache, images) and idle TTL/LRU pruning of derived images; tune with `--deps-ttl-days` (default 14) and
`--deps-max` (default 4).

The hub accepts an optional `--webhook-url URL` (or `DISPATCH_WEBHOOK_URL`) and POSTs a JSON summary
(`job_finished` event with text/message, job id, repo, state, exit code, host, duration, failure) on terminal
transitions. For dashboard **New job** and **Retry** jobs, run `dispatch sync-agent` on a checkout host (a
LaunchAgent works well), optionally restricting roots with `--root DIR`.

### Optional: Android API-37 worker image

The built-in Gradle image (`ghcr.io/cirruslabs/android-sdk:36`) ships Android API 36. A repository that needs
API 37 plus `build-tools 36.0.0` and `platform-tools` can use the optional recipe in
[`Dockerfile.android-sdk37`](Dockerfile.android-sdk37):

```sh
# build on each worker (or build once and docker save | ssh worker docker load)
docker build -t dispatch-android-sdk:37 -f deploy/Dockerfile.android-sdk37 .

# verify it from uid 1000, the uid jobs run as
docker run --rm --user 1000:1000 --entrypoint sh dispatch-android-sdk:37 \
  -c 'ls /opt/android-sdk-linux/platforms; echo $ANDROID_PLATFORM_VERSION'
```

The image keeps `ANDROID_HOME=/opt/android-sdk-linux` and reports `ANDROID_PLATFORM_VERSION=37`. A build plan
can then use `"image": "dispatch-android-sdk:37"` with `workdir: androidApp` and only a Gradle cache; no
per-job SDK copy or `sdkmanager` setup is needed. See the Gradle/Android example in the
[main README](../README.md#gradle-and-android). The built-in default image remains `android-sdk:36` for
portable defaults.

The image's SDK directory is root-owned and read-only for job uid 1000, so a build that targets an SDK package
not baked into the image (for example `compileSdk = 37`, `compileSdkMinor = 1`, which needs
`platforms;android-37.1`) must declare it in the plan's `install` list instead of relying on AGP's in-job SDK
installer:

```json
"install": [
  "/opt/android-sdk-linux/cmdline-tools/latest/bin/sdkmanager --sdk_root=/opt/android-sdk-linux --install 'platforms;android-37.1'"
]
```

On first use the worker runs those commands as root in a generated Docker build, tags the result as a cached
`dispatch-deps:<hash>` image, and reuses it for later jobs on that host. Add `'build-tools;37.0.0'` to the same
`sdkmanager` invocation when the project needs it. See the main README's Gradle/Android section for the full
plan.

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
[README §Hosts, SSH and native workers](../README.md#hosts-ssh-and-native-workers) for the command and limits.
Install the project toolchains on the worker itself. The backend requires Python 3.9+ and a POSIX `sh`
(on Windows use Git Bash).

## Host cleanup (best practice)

The agent cleans up after every job (see README §Worker cleanup): finished workspaces go immediately, stale
workspaces and orphan `dispatch.managed=1` containers are swept while jobs run, caches are LRU-pruned to
`--cache-max-mb` when idle, and dangling images are pruned hourly. Two things stay manual:

- **Obsolete tagged images** (old `dispatch-agent:<version>`, retired base images). Keep the pre-pull list
  (`engine-ci:1.100.1`, `python:3.14-slim`, `node:24-bookworm`, `ghcr.io/cirruslabs/android-sdk:36`,
  optional `dispatch-android-sdk:37`) and the current agent image; remove the rest by hand on the host:
  `ssh worker-docker 'docker rmi dispatch-agent:0.1 rust:1.100.1-bookworm'` (never
  `docker image prune -a --force` blindly — it deletes pre-pulls).
- **A one-off workspace/cache check:** `ssh <worker> 'du -sh <workspace_root>/* <cache_root>/*'` — the workspace
  root should be empty between jobs; the cache is capped by the agent. Mixing large Cargo and Gradle caches?
  Start the agent with a larger limit, e.g. `--cache-max-mb 12288`.

## Verify after deploying

```sh
curl -s http://hub.example:8129/healthz      # {"ok": true, "version": "2.6.0"}
dispatch --version                           # 2.6.0
dispatch doctor                              # versions match; no stale bridges/worker warnings
dispatch hosts                               # workers ready
dispatch run --repo ~/projects/dispatch --image python:3.14 -- 'python3 -m pytest -q'
```
