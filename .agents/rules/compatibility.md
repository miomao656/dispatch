# Compatibility rules

- Python **3.9+**, standard library only; CI runs 3.9 and 3.13. Avoid `match`, `X | Y` annotations, `tomllib`.
- No new runtime dependency without an explicit decision recorded in `pyproject.toml` and this rule.
- CLI/MCP/API are contracts: additive changes only inside `/v1`; breaking changes need a `/v2` or a major release.
- Keep the dashboard dependency-free (plain HTML/CSS/JS, no build step).
