# Security policy

## Reporting a vulnerability

Please **do not** open a public issue for a suspected vulnerability. Use GitHub's
[private vulnerability reporting](https://github.com/miomao656/dispatch/security/advisories/new) for this
repository. Include the affected version, a minimal reproduction, the impact, and any suggested mitigation.

Supported versions: the latest 2.x release receives security fixes; older releases are unsupported.

## Deployment notes

Dispatch is a **single-owner, trusted-network** tool. It has bearer-token authentication, but no built-in TLS,
RBAC, multi-tenancy, audit log, or rate limiting.

- Run the hub on a private network, VPN, or behind a TLS-terminating reverse proxy; never expose `:8129`
  directly to the public internet.
- Keep `DISPATCH_TOKEN`, per-host tokens and `agent.env` files out of source control, logs and issue reports.
  Rotate a token if it may have leaked; tokens are stored on the hub as issued.
- Only run trusted repositories and commands. Docker workers drop capabilities, use a non-root user and avoid
  mounting the Docker socket into jobs, but the **native backend has no container isolation** and runs on the
  worker with the agent's user permissions.
- Build-plan `install` commands are repository-controlled. They run as root (`USER root`) in a generated
  `docker build` derived from the plan's base image, with plan `env` passed as build args and a temporary
  build context containing only the generated Dockerfile (no workspace, caches or Docker socket). The
  result is tagged on the worker as `dispatch-deps:<hash>` and reused by matching plans; jobs run
  unprivileged in it. Only run trusted repositories; `install` is refused on native workers and local
  fallbacks.
- `dispatch sync-agent` trusts the hub (client-token protected) to name local checkout paths and sync them to
  workers; use `--root DIR` to restrict which local directories it may read, and run it only on hosts where
  the hub token is trusted. Dashboard **New job**/Retry jobs wait for such a sync client.
- Optional completion webhooks (`--webhook-url` / `DISPATCH_WEBHOOK_URL`) receive job metadata only (id, repo,
  state, exit code, host, duration, failure summary) — never env values or logs. Treat the webhook URL as a
  secret and terminate TLS at the receiving end.
- Local fallback (`state=local`) executes on the requesting device. The hub cannot stop that process; use
  `where=remote` when jobs must be hub-managed and cancellable.
- The detached `dispatch.follow` helper used by bounded MCP waits runs on the requester with the same
  privileges as local fallback; it does not bypass hub authentication or container boundaries.
- Treat artifacts and logs as untrusted input. They are size-capped and confined to configured roots, but
  review them before opening or executing.

## Scope

The security boundary is the hub token and the worker's own host security. Reports about documentation
examples, unsupported 0.x releases, or features explicitly listed as out of scope in
[USE-CASES.md](USE-CASES.md) may be closed as out of scope.
