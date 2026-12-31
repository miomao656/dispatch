# AGENTS.md — working on `dispatch`

`dispatch` is a build/test job dispatcher: a stdlib-only Python control plane + worker agents, a CLI, an MCP
bridge, a dashboard, and an embeddable library. Read this before changing anything.

## Map

| Path | What |
|---|---|
| `dispatch/server.py` | HTTP control plane: queue, placement, leases, retries, retention, dashboard, body caps |
| `dispatch/agent.py` | worker: heartbeat/lease, docker execution, timeouts, cancellation, self-cleanup (immediate workspace removal, orphan container sweep, idle cache/dangling-image prune) |
| `dispatch/scheduler.py` | pure placement/lease/staleness decisions (no I/O) |
| `dispatch/store.py` | SQLite schema, atomic claims, migrations, host/job CRUD |
| `dispatch/runner.py` | shared submit → sync → wait orchestration (CLI + MCP use it) |
| `dispatch/cli.py` | `dispatch` command line |
| `dispatch/mcp.py` | MCP stdio server (`validate/explain/submit/status/jobs/logs/cancel/retry/ack_cancel/hosts/images`) |
| `dispatch/web/index.html` | dashboard (no build step) |
| `tests/` | pytest suite, coverage gate |
| `USE-CASES.md` | the supported contract: 93 rows, each mapped to a proving test |
| `.agents/` | rules, skills and commands for coding agents working in this repo |
| `deploy/`, `bootstrap.sh` | per-role installation |

## Non-negotiables

1. **Keep `pytest` at 100 %** (`pyproject.toml` fails under 95 %). Never weaken, skip or delete a test to pass.
2. **No runtime dependencies** — stdlib only, Python 3.9+ syntax.
3. **No secrets** in the repo, specs, logs, or tests: tokens live in env files referenced by path only.
4. **Smallest correct change**; separate behaviour changes from refactors; read the code first.
5. **Use cases are a contract**: add the row to `USE-CASES.md` before implementing, and name the test after it.
6. **Docs ship with code**: README / deploy / use-case table / this file when behaviour or install changes.

## Traps already paid for (do not regress)

- A request handler named `finish` overrides `BaseHTTPRequestHandler.finish()` and silently hangs connections.
- Workspaces are a **host capability** (`workspace_root` from heartbeat), never invented by the server.
- Sync must map ownership to the worker (`rsync --no-owner`, `tar --no-same-owner`); `--cap-drop ALL` containers
  cannot write a tree owned by the requester's uid.
- Leases must be **renewed by heartbeat**; TTL is a heartbeat-silence budget, not a job duration.
- One running job per `(host, repo)`: build caches are not concurrency-safe.
- Pre-execution states (`queued`/`pending_sync`/`ready`) expire as stale; never let a job hang forever.
- A finished job workspace is disposable: remove it immediately (`remove_workspace`), and never let the
  cleanup path escape `workspace_root` (symlinks/`..` are refused). The TTL sweep is the crash fallback and
  must keep active jobs; caches are pruned only while idle.
- Orphan container cleanup relies on the `dispatch.managed=1` label; never remove containers that lack it
  (other workloads share the Docker hosts).

## Work loop

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest          # full suite, 100 % coverage
.venv/bin/python -m pytest -q --no-cov tests/test_server.py -k lease
```

For anything non-trivial: write the failing test, make the smallest change, re-run the suite, then report the
diff and the command output (a summary is not evidence). Follow `.agents/rules/` and use
`.agents/commands/` for repeatable operations.

## Releasing (maintainers)

1. Update `__version__` + `pyproject.toml`, run the suite.
2. `git tag -a vX.Y.Z -m … && git push origin vX.Y.Z`
3. `python -m build --wheel --sdist` then `gh release create vX.Y.Z dist/* --title … --notes …`
4. CI (`.github/workflows/tests.yml`) must be green on 3.9 and 3.13 before tagging.
