# Contributing

Thanks for helping improve dispatch. It is a Python 3.9+ project with **no runtime dependencies** (stdlib only).

## Development setup

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
```

The suite enforces the coverage gate and CI runs it on Python 3.9 and 3.13. Keep tests deterministic and use
the standard library in production code.

The dashboard also has a dependency-free Node DOM-harness test (skipped automatically when `node` is not
installed):

```sh
node tests/dashboard_js_test.mjs
```

## Changes

- Keep the change focused. Add or update a use case in [USE-CASES.md](USE-CASES.md) for user-visible behaviour
  and name the test after it.
- Read [AGENTS.md](AGENTS.md) for repository traps: the hub owns the queue, workers only heartbeat, leases are
  renewed by heartbeat, one running job per repository per host, and workspace/container cleanup must be safe.
- Do not include personal hostnames, internal addresses, tokens or local absolute paths in code, tests,
  fixtures, docs or commits. Use generic examples such as `hub.example`, `worker-a` and `/home/worker`.
- Update `CHANGELOG.md`, docs and tests in the same change. Behaviour changes should not be hidden in refactors.
- Never weaken, skip or delete a guard or test to make a change pass.
- Keep user-facing docs in sync: README, ONBOARDING, deploy/README and the docs index should all describe the
  same current version and commands. `python -m pytest` includes the repo-asset/docs contract checks.

## Pull requests

Describe the user-visible effect, the validation commands and their output, and any compatibility or security
impact. Keep commits focused; see [docs/versioning.md](docs/versioning.md) for what is stable in 2.x.

## Releasing (maintainers)

1. Update `pyproject.toml` and `dispatch/__init__.py` to the next semantic version; update `CHANGELOG.md` and
   docs/install references.
2. Run `.venv/bin/python -m pytest`, then build `python -m build --wheel --sdist` and verify the installed wheel
   and sdist.
3. Commit, push the release commit to `main`, and wait for CI to pass on Python 3.9 and 3.13.
4. Create an annotated tag `vX.Y.Z`, push it, and create the GitHub release with the wheel and sdist.
