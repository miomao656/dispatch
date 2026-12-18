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
    "long jobs should use wait=false and status(job_id), while wait=true returns the final job/log. "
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
          "default from .dispatch.toml or auto-detection. By default waits for the final job/log; "
          "set wait=false to return after queue/sync. `host` "
          "prefers that worker while healthy; a stale/offline pin falls back to a live "
          "worker or local execution. Auto falls back to local when no worker can take "
          "the job; `where=remote` queues instead. Supports `artifacts` globs (JUnit "
          "summary), `idempotency_key`, `cpus` and `memory_mb`.",
          {"repo_path": {"type": "string"},
           "cmd": {"type": "array", "items": {"type": "string"}},
           "image": {"type": "string", "description": "Worker image; omit or 'auto' to detect."},
           "repo": {"type": "string"},
           "needs": {"type": "array", "items": {"type": "string"}},
           "where": {"type": "string", "enum": ["auto", "local", "remote"]},
           "caches": {"type": "array", "items": {"type": "object"}},
           "artifacts": {"type": "array", "items": {"type": "string"}},
           "idempotency_key": {"type": "string"},
           "cpus": {"type": "number"},
           "memory_mb": {"type": "integer"},
           "timeout_s": {"type": "integer"},
           "host": {"type": "string"},
           "wait": {"type": "boolean", "description": "Wait for completion; default true for submit."}},
          ["repo_path"]),
    _tool("validate",
          "Validate a repository using .dispatch.toml or auto-detected defaults. Defaults: "
          "where=remote, wait=false (returns the queued job for status polling), needs=[linux], "
          "timeout=1800s. Use wait=true for the final job/log. Overrides cmd/image/where/host/"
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
    _tool("status", "Job state, exit code, duration and logs.",
          {"job_id": {"type": "string"}}, ["job_id"]),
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


def call_tool(name, arguments, http):
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    if name in ("submit", "validate", "explain"):
        validate = name in ("validate", "explain")
        if not isinstance(arguments.get("repo_path"), str) or not arguments["repo_path"]:
            raise ValueError("repo_path is required")
        args = dict(arguments)
        repo_path = args.pop("repo_path")
        wait = args.get("wait", name == "submit") if name != "explain" else False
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
        return _text({"status": code, "job": data})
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
