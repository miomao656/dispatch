# Wiring `dispatch` into coding harnesses

For a prioritised review of current MCP/session friction and proposed simplifications, see
[harness-ux-research.md](harness-ux-research.md).

One MCP server, many clients. Every harness launches the same stdio bridge, which reads one env file and talks to
the control plane over HTTP:

```
harness ──stdio──> ~/.local/bin/dispatch-mcp ──HTTP──> hub:8129
                          │
                          └─ ~/.config/dispatch/client.env  (DISPATCH_URL, DISPATCH_TOKEN)
CLI: dispatch ──wrapper sources the same client.env──> hub:8129
```

`./bootstrap.sh client` installs the bridge and writes `~/.local/bin/dispatch` as a wrapper that sources
`client.env`; plain `dispatch run …` therefore works in a new shell without exporting the token. A bare
`uv tool install` provides the CLI but not that wrapper. Verify the bridge standalone first:

```sh
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize"}' \
              '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | ~/.local/bin/dispatch-mcp | tail -1
# → {"result":{"tools":[{"name":"submit"},{"name":"status"},…]}}
```

## DSH (DeepSeek Harness)

Entry in `~/.dsh/cordis.patch.yml` (applied to every profile):

```yaml
- insert:
    - id: mcp-dispatch
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: dispatch
        transport: stdio
        command: /Users/you/.local/bin/dispatch-mcp
```

Tools surface as `mcp__dispatch__validate`, `…__explain`, `…__submit`, `…__status`, `…__jobs`, `…__logs`,
`…__cancel`, `…__retry`, `…__ack_cancel`, `…__hosts`, `…__images`. The MCP server instructions tell agents to
prefer `validate(repo_path)`
(`.dispatch/build.json` schema 2 or `.dispatch.toml`, adapters/auto-detected defaults, remote-first,
`wait=false`) over local builds; `explain(repo_path)` prints the resolved plan; `submit` is the custom-command
override. CLI parity: `dispatch explain --repo <path>`, `dispatch validate --repo <path>`, `dispatch images`.

Native workers advertise platform labels (`darwin,macos` on macOS; `windows` on Windows via Git Bash) and run
`dispatch-agent --backend native` (Python 3.9+, no Docker); `needs: ["darwin"]` jobs route to a live macOS
host and fall back locally only when `where=auto` has no eligible host. See
[README §Hosts, SSH and native workers](../README.md#hosts-ssh-and-native-workers).
The
`build-validation` skill (`bootstrap.sh client` installs it to `~/.dsh/skills/`) tells the model when to use them.

Verify: `dsh web --dump-config | grep mcp-dispatch`; run `dispatch-mcp --version` and `dispatch doctor`.
New sessions pick up a changed overlay; restart the app if the tool names do not appear.

## pi

```sh
pi mcp add dispatch -- ~/.local/bin/dispatch-mcp
pi mcp list          # dispatch: connected, 11 tools
```

Stored in `~/.pi/agent/mcp.json` (global; `-l` for a project). `pi mcp list --json` reports `state: connected`
and the 11 tool names; `pi mcp list` without `--json` shows `dispatch: connected, 11 tools (codemode, global)`.
With the default `exposure: codemode`, the model does **not** get `dispatch_hosts` as a direct tool — it calls
the `codemode` tool and uses `tools.mcp__dispatch__hosts({})`, `tools.mcp__dispatch__validate({repo_path})`,
`tools.mcp__dispatch__retry({job_id, fix: true})`, etc.

pi discovers skills only under `<agentDir>/skills` (default `~/.pi/agent/skills`, plus
`~/.pi/agent-thor/skills` for the alternate profile). Link the shared directory once:

```sh
ln -sfn ~/.agents/skills ~/.pi/agent/skills
ln -sfn ~/.agents/skills ~/.pi/agent-thor/skills   # if the agent-thor profile is used
```

Verify in a fresh one-shot with a local model: the system prompt's `<skills>` section should list
`build-validation` at `/Users/you/.pi/agent/skills/build-validation/SKILL.md`, and
`pi --provider local --model mistral-5-nano --thinking off --no-session --mode json -p 'Use codemode: return await tools.mcp__dispatch__hosts({});'`
should emit a `tool_execution_start` for `mcp__dispatch__hosts` and return the worker names.

## opencode

```sh
opencode mcp add dispatch --global -- ~/.local/bin/dispatch-mcp
opencode mcp list    # ✓ dispatch connected
```

Stored under `mcp.servers.dispatch` in `~/.config/opencode/opencode.json` (back up before hand-editing; prefer the
CLI, which writes the schema-correct entry).

`opencode mcp list` reports `✓ dispatch connected` once `opencode serve --service` is up (the first seconds
after the service starts may say `No MCP servers configured`; re-run). The service log shows
`mcp connected server=dispatch tools=11`. MCP tools are exposed through opencode's code-mode `execute` tool as
`tools.dispatch.hosts()`, `tools.dispatch.validate({repo_path})`, `tools.dispatch.retry({job_id, fix: true})`,
etc. Opencode watches `~/.agents/skills` directly, so `build-validation` is available without a symlink.

## pi-web

pi-web (`com.miomao.pi-web` LaunchAgent, `:30141`) reads pi's `~/.pi/agent/mcp.json` and the same
`~/.pi/agent/skills` directory, so the `~/.pi/agent/skills` link above covers it. Check connection without a
browser session (API uses Basic auth `pi:<PI_WEB_PASSWORD>` from `~/.config/pi-web/env`):

```sh
curl -sS -u "pi:$PW" http://127.0.0.1:30141/api/mcp    # servers list: dispatch enabled/validated
curl -sS -u "pi:$PW" -H 'Content-Type: application/json' -X POST \
  -d '{"scope":"global","name":"dispatch"}' http://127.0.0.1:30141/api/mcp/test
# → state=connected, toolCount=11, serverInfo.version=2.7.1
```

After changing `~/.pi/agent/mcp.json` or skills, restart with
`launchctl kickstart -k gui/$(id -u)/com.miomao.pi-web`.

## Instructions (the "skill" part)

MCP only exposes tools; the harness still has to know when to reach for them:

| Harness | Instruction file | How it gets the dispatch guidance |
|---|---|---|
| DSH | `~/.dsh/AGENTS.md` → `~/.config/opencode/AGENTS.md` (symlink) | "Build validation — dispatch" block + the `build-validation` skill |
| pi | `~/.pi/agent/AGENTS.md` | same block |
| pi | `~/.pi/agent-thor/AGENTS.md` (alternate profile) | symlink to `~/.pi/agent/AGENTS.md`; skills via `~/.pi/agent-thor/skills` |
| opencode | `~/.config/opencode/AGENTS.md` | same block (shared with DSH) |
| pi-web | pi's agent dir (`~/.pi/agent/AGENTS.md` + `skills/`) | same block and skills as pi |

The canonical playbook lives in the repo at `.agents/skills/build-validation/SKILL.md`. The AGENTS blocks are
the always-on trigger: they name the harness-specific tools (`mcp__dispatch__*` for DSH, `dispatch_*` for
pi/opencode via codemode namespaces), require dispatch for Linux-capable builds/tests over ~5 s, call out the
macOS-only exception and image examples, and point to the skill for the full workflow. Shared rules also cover
the failure-hint/`retry --fix` flow and dashboard `sync-agent` requirement.

## Removing or rotating

```sh
pi mcp remove dispatch
opencode mcp remove dispatch            # if the version supports it; otherwise delete mcp.servers.dispatch
# DSH: delete the mcp-dispatch entry from ~/.dsh/cordis.patch.yml
```

Rotating the **client token** (e.g. after a leak): update `~/.config/dispatch/client.env` and the hub's
`~/.config/dispatch/dispatch.env`, restart the hub unit; all three harnesses read the client env file at launch.
Host tokens are unrelated to harnesses and rotate with `dispatch host-rotate <name>`.

## Reload semantics (important)

`dispatch doctor` is the quickest freshness check: it compares the local package/hub versions and reports any
`dispatch-mcp` process that started before the installed source changed. `dispatch-mcp --version` prints the
version a new bridge will run.

- Editing `~/.dsh/cordis.patch.yml` is picked up **live**: the loader re-applies the overlay and remounts the MCP
  client, so a fresh agent sees the new tool catalog without restarting the app. Verify with
  `cordis_inspect` → `Config.listConfigs` (`include:mcp-dispatch` present) and a new session/subagent that lists
  its tools.
- **Tool catalogs are bound per agent/session.** A session that started before the MCP client was mounted keeps its
  old tool list; it does not gain `mcp__dispatch__*` mid-flight. Open a new session (or restart that session) to use
  them. Meanwhile `dispatch run …` works in any shell through the bootstrap wrapper (or after exporting the
  client env manually).
- The mounted client caches the server's tool list. Renaming/adding tools in `dispatch/mcp.py` is not visible to an
  already-mounted bridge until the patch entry changes (any config edit remounts it) or the app restarts.

In practice, if a harness reports **`MCP connection closed`** or still exposes an old tool schema after a
`dispatch/mcp.py` change:

- **DSH web** (launchd service `com.deepseek.dsh-web`):
  `launchctl kickstart -k gui/$(id -u)/com.deepseek.dsh-web`. New sessions then launch a fresh bridge.
- **DSH desktop**: quit/reopen the app, or terminate that session's `python -m dispatch.mcp` child; the app
  respawns it on the next tool call. A crashed old bridge leaves its in-flight job `pending_sync`; cancel it
  with `dispatch cancel <job-id>` before retrying.
- **opencode**: restart `opencode serve --service` (or the Rune/OpenCode app). `opencode mcp list` may report
  `No MCP servers configured` for the first seconds while the service starts; re-run it. Back up
  `~/.config/opencode/opencode.json` before `opencode mcp add` — older versions can rewrite unrelated model
  settings while adding an MCP entry.
- **pi**: the bridge is launched per session; `pi mcp list` is enough to verify the fresh bridge.

Verification after any bridge restart: `dispatch doctor` should report `ok: true` with no stale bridges;
`mcp__dispatch__hosts` (DSH) or `dispatch_hosts` (`pi mcp list` tools) should return the live ready hosts
(stale workers are shown as `stale`), and a submit with
`artifacts: ["junit.xml"]` should return `artifacts` + `test_summary` in the job payload (and no internal
`_placement` field).
