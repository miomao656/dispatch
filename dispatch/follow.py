"""Detached follow-up runner for bounded MCP waits.

The MCP bridge spawns this module with a JSON spec on stdin. It submits/continues
the job over HTTP and emits newline-delimited JSON events on stdout. If the
bridge has already returned and closed its read end, event writes are best-effort
so local execution can still finish and post its result.
"""
import json
import os
import sys

from . import runner
from .cli import http_json


def run_follow(spec, http, emit):
    repo_path = spec.pop("repo_path")
    on_submitted = lambda job: emit({"type": "submitted", "job": job})
    try:
        job, code = runner.run_job(http, repo_path, on_submitted=on_submitted, **spec)
    except BaseException as exc:
        emit({"type": "error", "error": str(exc)})
        return 125
    emit({"type": "result", "job": job, "status": code})
    return 0


def main():  # pragma: no cover - entry point
    spec = json.load(sys.stdin)
    base = os.environ.get("DISPATCH_URL", "http://127.0.0.1:8129").rstrip("/")
    token = os.environ.get("DISPATCH_TOKEN", "")

    def http(method, path, body=None):
        return http_json(method, base + path, body, token, timeout=30)

    def emit(event):
        try:
            sys.stdout.write(json.dumps(event) + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            pass

    return run_follow(spec, http, emit)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
