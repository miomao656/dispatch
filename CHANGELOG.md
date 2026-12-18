# Changelog

All notable user-visible changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and releases use
[Semantic Versioning](https://semver.org/).

## [1.0.0] — 2026-12-18

The first production release. The CLI, `/v1/*` HTTP API, MCP tools, and
`.dispatch/build.json` schema 2 are the stable 1.x interfaces; see
[docs/versioning.md](docs/versioning.md).

### Added

- Build plans (`.dispatch/build.json` schema 2, legacy `.dispatch.toml`), built-in adapters,
  `dispatch explain`/`validate`, and image discovery.
- Native worker backend for macOS, Linux and Windows (Git Bash), in addition to hardened Linux Docker workers.
- Optional artifacts, JUnit summaries, timing metrics, idempotency keys, resource limits and cross-process
  local fallback slots.
- Documentation: onboarding tracks, deployment templates, and [How dispatch works](docs/how-it-works.md) with
  architecture, placement, lifecycle and sequence diagrams.
- Release policy and project docs: [CHANGELOG.md](CHANGELOG.md), [SECURITY.md](SECURITY.md),
  [CONTRIBUTING.md](CONTRIBUTING.md), [docs/versioning.md](docs/versioning.md).

### Fixed

- Dashboard labels `local` fallback jobs distinctly instead of showing them as `running`.
- Orphaned local fallback jobs are failed by the reaper after two timeout budgets plus stale grace, so they
  cannot stay in the active list forever.
- Stale workers are reported as `stale` by the API, CLI and dashboard; placement continues to require a fresh
  heartbeat.
- Cancelling a `local` job at the hub is rejected with a clear requester-owned message rather than silently
  changing state; the dashboard hides the cancel action for local jobs and their result still completes.

### Changed

- Project documentation and examples use generic hostnames, addresses and paths; personal deployment state is
  not part of the repository.
