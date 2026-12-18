"""Minimal MCP (stdio, newline-delimited JSON-RPC) bridge to the manager API."""
import json
import os
import sys

from . import __version__
from . import profile as profiles
from . import runner as job_runner
from .cli import http_json

PROTOCOL = "2024-11-05"
INSTRUCTIONS = (
    "Use dispatch for Linux-capable builds/tests instead of local cargo/pytest/verify commands. "
    "Start with validate(repo_path): it reads .dispatch/build.json (schema 2) or .dispatch.toml "
    "(image, cmd, setup, workdir, cache, where, timeout_s) or auto-detects Cargo/Python/Node/Gradle "
    "adapters. validate defaults to where=remote and wait=false; "
    "validate and submit return after submit/sync by default (wait=false). Poll status(job_id) or "
    "jobs(limit=..., repo=..., state=..., host=...) for compact summaries, and read logs(job_id, tail=...) "
    "only when needed. Pass wait=true for a blocking final job/log on short jobs. "
    "submit accepts custom cmd/image; image defaults to auto-detection. macOS-only work (xcodebuild, "
    "iOS, CoreAudio/VST3/AU) can use a registered native macOS worker with needs=['darwin'] "
    "(image ignored); with no eligible host, where=auto falls back to local execution, while "
    "where=remote queues. Available images: "
    "engine-ci:1.100.1 (Rust), python:3.14-slim, node:24-bookworm, "
    "ghcr.io/cirruslabs/android-sdk:36 (Android)."
)


def _tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required}}


TOOLS = [
    _tool("submit",
          "Submit a build/test job, sync the working tree to the assigned host. `cmd` and `image` "
          "default from .dispatch.toml or auto-detection. Returns after submit/sync by default "
          "(wait=false); set wait=true to wait for the final job/log. `host` "
          "prefers that worker while healthy; a stale/offline pin falls back to a live "
          "worker or local execution. Auto falls back to local when no worker can take "
          "the job; `where=remote` queues instead. Supports `artifacts` globs (JUnit "
          "summary), `idempotency_key`, `cpus` and `memory_mb`.",
          {"repo_path": {"type": "string"},
           "cmd": {"type": "array", "items": {"type": "string"}},
           "image": {"type": "string", "description": "Worker image; omit or 'auto' to detect."},
           "needs": {"type": "array", "items": {"type": "string"}},
           "where": {"type": "string", "enum": ["auto", "local", "remote"]},
           "caches": {"type": "array", "items": {"type": "object"}},
           "artifacts": {"type": "array", "items": {"type": "string"}},
           "idempotency_key": {"type": "string"},
           "cpus": {"type": "number"},
           "memory_mb": {"type": "integer"},
           "timeout_s": {"type": "integer"},
           "host": {"type": "string"},
           "wait": {"type": "boolean", "description": "Wait for completion; default false."}},
          ["repo_path"]),
    _tool("validate",
          "Validate a repository using .dispatch.toml or auto-detected defaults. Defaults: "
          "where=remote, wait=false (returns the queued job for status polling), needs=[linux], "
          "timeout=1800s. Use wait=true for the final job/log. Supports idempotency_key. "
          "Overrides cmd/image/where/host/"
          "timeout_s/caches/cpus/memory_mb/artifacts.",
          {"repo_path": {"type": "string"},
           "cmd": {"type": "array", "items": {"type": "string"}},
           "image": {"type": "string", "description": "Worker image; omit or 'auto' to detect."},
           "needs": {"type": "array", "items": {"type": "string"}},
           "where": {"type": "string", "enum": ["auto", "local", "remote"]},
           "caches": {"type": "array", "items": {"type": "object"}},
           "artifacts": {"type": "array", "items": {"type": "string"}},
           "cpus": {"type": "number"},
           "memory_mb": {"type": "integer"},
           "timeout_s": {"type": "integer"},
           "host": {"type": "string"},
           "idempotency_key": {"type": "string"},
           "wait": {"type": "boolean", "description": "Wait for completion; default false for validate."}},
          ["repo_path"]),
    _tool("explain",
          "Show the resolved build plan for a repo without submitting a job: source, adapter, image, "
          "cmd (with setup/workdir folded in), cache, artifacts, needs, timeout and test_summary. "
          "Uses validate defaults (remote/timeout 1800/linux).",
          {"repo_path": {"type": "string"},
           "cmd": {"type": "array", "items": {"type": "string"}},
           "image": {"type": "string"},
           "where": {"type": "string", "enum": ["auto", "local", "remote"]},
           "host": {"type": "string"},
           "timeout_s": {"type": "integer"},
           "caches": {"type": "array", "items": {"type": "object"}},
           "artifacts": {"type": "array", "items": {"type": "string"}},
           "needs": {"type": "array", "items": {"type": "string"}},
           "cpus": {"type": "number"},
           "memory_mb": {"type": "integer"}},
          ["repo_path"]),
    _tool("status", "Job state, exit code, duration and a compact summary; use logs for output.",
          {"job_id": {"type": "string"}}, ["job_id"]),
    _tool("jobs",
          "List recent jobs newest-first as compact summaries, optionally filtered by repo, state or "
          "host. Use this to recover a job id after context loss; call logs(job_id) for output.",
          {"limit": {"type": "integer", "description": "Maximum jobs to return (1-100, default 10)."},
           "repo": {"type": "string"},
           "state": {"type": "string", "description": "For example queued, running, local, done, failed."},
           "host": {"type": "string"}},
          []),
    _tool("logs", "Read the log for a job; use optional tail to return only the last N lines.",
          {"job_id": {"type": "string"},
           "tail": {"type": "integer", "description": "Return only the last N lines (positive)."}},
          ["job_id"]),
    _tool("cancel", "Cancel a queued or running job.",
          {"job_id": {"type": "string"}}, ["job_id"]),
    _tool("retry", "Re-queue a finished (done/failed/cancelled) job.",
          {"job_id": {"type": "string"}}, ["job_id"]),
    _tool("hosts", "List worker hosts and their state.", {}, []),
    _tool("images", "List default worker images and the commands that auto-select them.", {},
          []),
]


def _text(payload):
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


def _job_payload(job):
    if isinstance(job, dict):
        return {key: value for key, value in job.items() if not key.startswith("_")}
    return job


def _job_summary(job):
    if not isinstance(job, dict):
        return job
    keys = ("id", "repo", "state", "host", "exit_code", "duration", "error", "cache_hit",
            "elapsed", "created", "updated", "timings", "test_summary", "artifacts")
    out = {key: job[key] for key in keys if key in job}
    if "state" in job:
        out["next"] = "logs" if job["state"] in ("done", "failed", "cancelled") else "poll"
    return out


def call_tool(name, arguments, http):
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    if name in ("submit", "validate", "explain"):
        validate = name in ("validate", "explain")
        if not isinstance(arguments.get("repo_path"), str) or not arguments["repo_path"]:
            raise ValueError("repo_path is required")
        args = dict(arguments)
        repo_path = args.pop("repo_path")
        wait = args.get("wait", False) if name != "explain" else False
        if not isinstance(wait, bool):
            raise ValueError("wait must be a boolean")
        resolved = profiles.resolve(
            repo_path,
            cmd=args.get("cmd"),
            image=args.get("image"),
            where=args.get("where"),
            host=args.get("host"),
            timeout_s=args.get("timeout_s"),
            caches=args.get("caches"),
            artifacts=args.get("artifacts"),
            needs=args.get("needs"),
            cpus=args.get("cpus"),
            memory_mb=args.get("memory_mb"),
            default_where="remote" if validate else "auto",
            default_timeout=1800 if validate else 600,
            default_needs=["linux"] if validate else (),
        )
        if name == "explain":
            return _text({"plan": resolved})
        job, code = job_runner.run_job(
            http, repo_path,
            cmd=resolved["cmd"],
            image=resolved["image"],
            needs=resolved["needs"],
            where=resolved["where"],
            caches=resolved["caches"],
            artifacts=resolved["artifacts"],
            idempotency_key=args.get("idempotency_key"),
            cpus=resolved["cpus"],
            memory_mb=resolved["memory_mb"],
            timeout=int(resolved["timeout"]),
            host=resolved["host"],
            blocking=wait)
        return _text({"status": code, "job": _job_payload(job)})
    if name == "status":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        code, data = http("GET", "/v1/jobs/" + arguments["job_id"])
        if code == 200 and isinstance(data, dict):
            data = _job_summary(data)
        return _text({"status": code, "job": data})
    if name == "jobs":
        limit = arguments.get("limit", 10)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
            raise ValueError("limit must be an integer between 1 and 100")
        filters = {}
        for field in ("repo", "state", "host"):
            value = arguments.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError("%s must be a string" % field)
            if value:
                filters[field] = value
        code, data = http("GET", "/v1/jobs?sort=created&order=desc")
        if code != 200 or not isinstance(data, dict):
            return _text({"status": code, "jobs": [],
                          "error": data.get("error") if isinstance(data, dict) else str(data)})
        jobs = [job for job in data.get("jobs", [])
                if isinstance(job, dict) and all(job.get(field) == value
                                                  for field, value in filters.items())]
        jobs.sort(key=lambda job: (float(job.get("created") or 0), str(job.get("id") or "")),
                  reverse=True)
        listed = [_job_summary(job) for job in jobs[:limit]]
        return _text({"status": code, "jobs": listed, "count": len(listed),
                      "total_matching": len(jobs)})
    if name == "logs":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        tail = arguments.get("tail")
        if tail is not None and (isinstance(tail, bool) or not isinstance(tail, int) or tail < 1):
            raise ValueError("tail must be a positive integer")
        code, data = http("GET", "/v1/jobs/" + arguments["job_id"])
        if code != 200 or not isinstance(data, dict):
            return _text({"status": code, "job_id": arguments["job_id"],
                          "error": data.get("error") if isinstance(data, dict) else str(data)})
        logs = data.get("logs") or ""
        truncated = False
        if tail is not None:
            lines = logs.splitlines(keepends=True)
            if len(lines) > tail:
                logs = "".join(lines[-tail:])
                truncated = True
        return _text({"status": code, "job_id": arguments["job_id"], "state": data.get("state"),
                      "logs": logs, "truncated": truncated})
    if name == "cancel":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        code, data = http("DELETE", "/v1/jobs/" + arguments["job_id"])
        return _text({"status": code, "job": data})
    if name == "retry":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        code, data = http("POST", "/v1/jobs/%s/retry" % arguments["job_id"], {})
        return _text({"status": code, "job": data})
    if name == "hosts":
        code, data = http("GET", "/v1/hosts")
        return _text({"status": code, "hosts": data.get("hosts", [])})
    if name == "images":
        return _text({"images": profiles.DEFAULT_IMAGES})
    raise ValueError("unknown tool %r" % name)


def handle(request, http):
    if not isinstance(request, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}
    method = request.get("method")
    request_id = request.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id,
                "result": {"protocolVersion": PROTOCOL,
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "dispatch", "version": __version__},
                           "instructions": INSTRUCTIONS}}
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}
    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": request_id,
                "result": {"resourceTemplates": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"prompts": []}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32602, "message": "params must be an object"}}
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        try:
            result = call_tool(name, arguments, http)
        except (KeyError, TypeError, ValueError) as exc:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32602, "message": str(exc)}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32603, "message": "internal error: %s" % exc}}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": -32601, "message": "method not found"}}


def serve(stdin=None, stdout=None, http=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    base = os.environ.get("DISPATCH_URL", "http://127.0.0.1:8129").rstrip("/")
    token = os.environ.get("DISPATCH_TOKEN", "")
    http = http or (lambda method, path, body=None: http_json(
        method, base + path, body, token))
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        try:
            response = handle(request, http)
        except Exception as exc:  # pragma: no cover - defensive
            response = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                        "error": {"code": -32603, "message": "internal error: %s" % exc}}
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


def main():  # pragma: no cover - entry point
    serve()


if __name__ == "__main__":  # pragma: no cover
    main()
