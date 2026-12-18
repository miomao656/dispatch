# Versioning and compatibility

Dispatch follows [Semantic Versioning](https://semver.org/): `MAJOR.MINOR.PATCH`.

## Stable in 2.x

The following are public interfaces. Backward-incompatible changes require a new major version:

- CLI commands and their documented flags, exit-code contract and JSON/plain output modes.
- HTTP `/v1/*` endpoints, authentication headers and documented JSON field names/semantics.
- MCP tool names, argument names and the documented result shape.
- `.dispatch/build.json` schema 2 and the documented compatibility subset of `.dispatch.toml`.
- On-disk SQLite state: upgrading must preserve existing jobs, hosts and credentials through the built-in
  migrations. Downgrading a database after a newer release is not supported.
- Job state names and their meaning: `queued`, `pending_sync`, `ready`, `running`, `local`, `done`, `failed`,
  `cancelled`; host statuses `ready`, `draining` and the effective public `stale` state.

2.0.0 intentionally changed three MCP behaviors from 1.x: `validate` and `submit` default to `wait=false`,
`status` returns a compact summary without logs (use `logs`), and the unused `submit.repo` argument was removed.
The HTTP `/v1/*` and CLI contracts are unchanged; see [CHANGELOG.md](../CHANGELOG.md).

2.1.0 adds dual-era MCP `2026-07-28` support (legacy `initialize` remains), compact blocking summaries with
optional `wait_seconds`, `repo_path` in job metadata/filters, server-side `jobs` filtering/`limit`/`total_matching`,
additional job-summary hints, and MCP `isError` on failed calls. These are additive except that blocking MCP
responses no longer inline `logs`; use `logs(job_id, tail=...)`.

## Not part of the compatibility promise

- Internal Python modules/functions not exported by the CLI, HTTP API or MCP bridge.
- Exact log wording, dashboard styling and the ordering of unordered JSON object keys.
- Resource limits on the native backend (`image`, `cpus`, `memory_mb` are accepted but not enforced there).
- Deployment examples, default example hostnames, and third-party services.

## Deprecation

A deprecated stable interface gets a `Deprecation` note in `CHANGELOG.md` and docs for at least one minor
release before removal in a major release. Security fixes may require an immediate behavior change; such a
change is documented in `SECURITY.md` or the release notes.

## Releases

Release notes live in [CHANGELOG.md](../CHANGELOG.md). Patch releases are backward-compatible bug fixes,
minor releases add backward-compatible behavior, and major releases may change stable interfaces.
