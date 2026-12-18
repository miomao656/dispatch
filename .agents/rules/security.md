# Security rules

- Never commit tokens, keys, or keystores. Client/host tokens are read from env files (0600), referenced by path.
- Job containers: no docker socket, `--cap-drop ALL`, `--user <host uid>`, no host paths outside the workspace.
- Validate everything that becomes a path: `safe_rel_path` for cache paths, workspace must live under the host root.
- Sync excludes secrets and machine files (`keystore`, `*.keystore`, `*.jks`, `local.properties`).
- Cap request bodies (`max_body_bytes`) and logs (`max_log_bytes`) before storing them.
