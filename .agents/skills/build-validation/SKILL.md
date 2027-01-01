---
name: build-validation
description: Run builds and tests through the dispatch service instead of the local machine.
---

# Running validation through `dispatch`

Use the dispatch MCP tools when you need a real build/test result. On a
Linux-capable project, load this skill and submit **before** running a local build/test. The default call is
`validate(repo_path)`: it reads `.dispatch/build.json` (schema 2) or `.dispatch.toml`, built-in adapters
(`cargo`, `pytest`, `node`, `gradle`) or auto-detects, sends remotely, and returns a queued job (`wait=false`);
poll `status` for the result. Use `explain(repo_path)` to see the resolved plan, source, adapter, effective
cmd (setup/workdir folded in), caches, artifacts and timeout without submitting. `submit` is for custom
commands/overrides.

## When

- **Use dispatch** for `cargo check/clippy/test`, `pytest`, `vitest`, `./gradlew` unit tests and APK builds —
  anything that runs on Linux and takes more than ~5 s. Do not silently fall back to local builds.
- **macOS/iOS work** (`xcodebuild`, iOS simulators, CoreAudio/VST3/ObjC/AU): no native macOS dispatch host is
  currently registered, so this runs locally. If a native macOS worker is registered, send
  `needs:["darwin"]`: it routes remotely; with no eligible host, `where=auto` falls back local, while
  `where="remote"` queues. Native workers ignore `image` and Docker CPU/memory limits; project toolchains
  (Xcode, Rust, ffmpeg) must be installed on the Mac itself. Intel macOS cannot run arm64-only prebuilt
  dependencies (e.g. `ort-sys`); use Apple Silicon for those.
- If an image lacks a system library, don't switch to local Linux builds: add an `install` command (see
  below) or report the gap if it cannot be fixed in a plan.
- If a build needs extra OS/SDK packages (for example Android `platforms;android-37.1` via `sdkmanager`,
  or `apt-get install`), add the root command to the plan's `install` list (or `submit(..., install=[...])`)
  instead of editing the image: a Docker worker runs it once as root, caches the derived
  `dispatch-deps:<hash>` image, and later jobs reuse it. `setup` stays unprivileged and cannot write
  root-owned SDK directories. `install` jobs require a Docker worker.
- For interactive checks under ~5 s, running locally is still fine.

Image examples: Rust/Linux `engine-ci:1.100.1`; Python `python:3.14-slim`; Node `node:24-bookworm`;
Android `ghcr.io/cirruslabs/android-sdk:36`, or optional API-37 image `dispatch-android-sdk:37` built from
`deploy/Dockerfile.android-sdk37` and loaded on the worker.

## Harness tool surfaces

- **DSH:** direct tools `mcp__dispatch__*` (`validate`, `explain`, `submit`, `retry`, `hosts`, …).
- **pi / pi-web:** MCP is exposed through the `codemode` tool — call `tools.mcp__dispatch__hosts({})`,
  `tools.mcp__dispatch__validate({repo_path})`, `tools.mcp__dispatch__retry({job_id, fix: true})`, etc.
  `pi mcp list --json` shows `state: connected` and the 11 tool names.
- **opencode:** MCP is exposed through its code-mode `execute` tool as `tools.dispatch.hosts()`,
  `tools.dispatch.validate({repo_path})`, `tools.dispatch.retry({job_id, fix: true})`, etc.
  `opencode mcp list` shows `✓ dispatch connected`.
- **CLI:** `dispatch validate --repo PATH`, `dispatch explain --repo PATH`, `dispatch retry <id> --fix`.
- Shared skills live in `~/.agents/skills` (DSH and opencode read this directly; pi/pi-web read
  `~/.pi/agent/skills`, symlinked to `~/.agents/skills`).

## How

1. `validate` with `repo_path` (absolute local path). It uses `.dispatch/build.json` schema 2 or
   `.dispatch.toml` (including `adapter`, `setup`, `install`, `android_sdk`/`apt` presets, `workdir`,
   `test_summary`) and adapters/auto-detection for `cmd`, `image`, cache and defaults; explicit
   `cmd`/`image`/`where`/`host`/`timeout_s` override. `explain(repo_path)` adds build advice and worker
   preflight (eligibility, image/derived `dispatch-deps` cache status); `dispatch prepare --repo PATH`
   prewarms the derived image. Defaults:
   `where=remote`, `wait=false`, `timeout=1800`, `needs=["linux"]`. For a custom build use
   `submit(repo_path, cmd, image, ...)`; `image` may be omitted/`auto`, and `images` lists known defaults.
2. `status` with the returned id until `state` is `done`, `failed` or `cancelled`. Pass `wait=true` to
   `validate`/`submit` when you want a short blocking wait: it uses a 25-second budget (MCP HTTP 30 s),
   returns the final summary if the job finishes, or the job id to poll while sync/local work continues in a
   detached `dispatch.follow` helper. Blocking responses do not inline logs; use `logs(job_id)`.
3. Read the compact result first; `status` returns the full log and timings. A `cache_hit: true` job returns
   the log of the run that populated the cache. Failed jobs include a `failure` block
   (`kind`/`summary`/`hint`/optional `install`); apply its suggestion with `retry(job_id, fix=true)` or
   `retry(job_id, install=[...])`, or CLI `dispatch retry <id> --fix`. Dashboard/retried jobs need a sync
   client (`dispatch retry` on the checkout host or `dispatch sync-agent`).
4. `cancel` to stop work you no longer need; `retry` to re-queue a finished job; `hosts` to check drain state
   and worker agent version/features/inventory; `doctor` (with `--fix`) to clear stale bridges/outdated
   workers.
5. If a job fails in a way that looks environmental, reproduce the same command locally once before reporting a
   dispatch bug — the service runs the same image and command.
6. CLI fallback: `dispatch run --repo <path> --image <img> -- <cmd>`; the installed wrapper sources
   `~/.config/dispatch/client.env`. `dispatch hosts` shows worker/drain state. Prefer MCP
   `validate(repo_path)` in agent sessions because it needs no image/cmd choices when a `.dispatch.toml` or
   recognized project exists.
7. Bridge health: run `dispatch-mcp --version` and `dispatch doctor` when MCP tools seem missing, stale, or
   after an upgrade; start a fresh harness session/reload the bridge if `doctor` flags a stale process.

## Rules

- Never sync or embed secrets: signing keystores and `local.properties` are excluded by the client.
- Exclude large non-build paths (agent debug folders, generated reports, logs) with a repo-root
  `.dispatchignore` (one glob per line; no-slash patterns match at any depth, patterns with `/` match from
  the repo root). It applies to rsync, tar sync and `tree_id`, so excluded changes do not bust the cache.
- `.git` metadata syncs by default (linked worktrees are materialized as standalone git dirs on the worker)
  so git-aware validators work; add `.git` to `.dispatchignore` only when the build/validation does not need
  Git metadata.
- Long jobs are fine: workers renew their lease on every heartbeat (60 s TTL), so a 15-minute build will not be
  requeued.
- One running job per `(host, repo)` — a second job of the same repo queues until the first finishes.
