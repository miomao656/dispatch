"""Minimal MCP (stdio, newline-delimited JSON-RPC) bridge to the manager API."""
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode

from . import __version__
from . import preflight
from . import profile as profiles
from . import runner as job_runner
from .cli import http_json

PROTOCOL = "2026-07-28"
LEGACY_PROTOCOL = "2025-06-18"
LEGACY = ("2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED = (PROTOCOL,) + LEGACY
MCP_WAIT_SECONDS_MAX = 25.0
MCP_HTTP_TIMEOUT = 30.0
DETACHED_SUBMIT_GRACE = 35.0
_DEFAULT_RUN_JOB = job_runner.run_job
PROTOCOL_META = "io.modelcontextprotocol/protocolVersion"
CAPS_META = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"
INSTRUCTIONS = (
    "Use dispatch for Linux-capable builds/tests instead of local cargo/pytest/verify commands. "
    "Start with validate(repo_path): it reads .dispatch/build.json (schema 2) or .dispatch.toml "
    "(image, cmd, setup, install, workdir, cache, where, timeout_s) or auto-detects "
    "Cargo/Python/Node/Gradle "
    "adapters. validate defaults to where=remote and wait=false; "
    "validate and submit return after submit/sync by default (wait=false). Poll status(job_id) or "
    "jobs(limit=..., repo=..., state=..., host=...) for compact summaries, and read logs(job_id, tail=...) "
    "only when needed. Pass wait=true for a blocking final summary on short jobs; optionally bound it "
    "with wait_seconds. Blocking MCP waits use a 25-second budget; sync and local execution continue in a "
    "detached helper process while the call returns the job id to poll. With wait=true, where=auto is "
    "placed as remote so a bounded wait does not start an implicit local run; explicit where=local runs "
    "in the detached helper process. "
    "Failed jobs include a `failure` block with kind, summary, hint and optional install commands; "
    "explain also returns advice and worker preflight; retry accepts install overrides or fix=true. "
    "submit accepts custom cmd/image; image defaults to auto-detection. macOS-only work (xcodebuild, "
    "iOS, CoreAudio/VST3/AU) can use a registered native macOS worker with needs=['darwin'] "
    "(image ignored); with no eligible host, where=auto falls back to local execution, while "
    "where=remote queues. Call images() for worker images and hosts() for current host availability."
    " Use ack_cancel(job_id) to acknowledge cancellation after confirming a dead worker."
)


def _tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required}}


TOOLS = [
    _tool("submit",
          "Submit a build/test job, sync the working tree to the assigned host. `cmd` and `image` "
          "default from .dispatch.toml or auto-detection. Returns after submit/sync by default "
          "(wait=false); set wait=true for a compact final summary. `host` "
          "prefers that worker while healthy; a stale/offline pin falls back to a live "
          "worker or local execution. Auto falls back to local when no worker can take "
          "the job; `where=remote` queues instead. Blocking waits use a 25-second budget and continue "
          "sync/local work in a detached helper process while returning a job id to poll; with wait=true, "
          "where=auto is treated as remote (explicit where=local runs in the detached helper). "
          "Supports `artifacts` globs (JUnit "
          "summary), `idempotency_key`, `cpus`, `memory_mb`, and `install` (root dependency-install "
          "shell commands baked once into a cached worker image).",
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
           "env": {"type": "object", "additionalProperties": {"type": "string"}},
           "services": {"type": "array", "items": {"type": "object"}},
           "install": {"type": "array", "items": {"type": "string"}},
           "timeout_s": {"type": "integer"},
           "host": {"type": "string"},
           "wait": {"type": "boolean", "description": "Wait for completion; default false."},
           "wait_seconds": {"type": "number",
                            "description": "With wait=true, maximum seconds to wait for completion before returning a job id to poll (remote poll budget capped at 25s; local fallback runs inline)."}},
          ["repo_path"]),
    _tool("validate",
          "Validate a repository using .dispatch.toml or auto-detected defaults. Defaults: "
          "where=remote, wait=false (returns the queued job for status polling), needs=[linux], "
          "timeout=1800s. Use wait=true for a compact final summary. Supports idempotency_key. "
          "Blocking waits use a 25-second budget and continue sync/local work in a detached helper process; "
          "wait=true with where=auto is placed remotely instead of falling back locally. "
          "Overrides cmd/image/where/host/"
          "timeout_s/caches/cpus/memory_mb/artifacts/install.",
          {"repo_path": {"type": "string"},
           "cmd": {"type": "array", "items": {"type": "string"}},
           "image": {"type": "string", "description": "Worker image; omit or 'auto' to detect."},
           "needs": {"type": "array", "items": {"type": "string"}},
           "where": {"type": "string", "enum": ["auto", "local", "remote"]},
           "caches": {"type": "array", "items": {"type": "object"}},
           "artifacts": {"type": "array", "items": {"type": "string"}},
           "cpus": {"type": "number"},
           "memory_mb": {"type": "integer"},
           "env": {"type": "object", "additionalProperties": {"type": "string"}},
           "services": {"type": "array", "items": {"type": "object"}},
           "install": {"type": "array", "items": {"type": "string"}},
           "timeout_s": {"type": "integer"},
           "host": {"type": "string"},
           "idempotency_key": {"type": "string"},
           "wait": {"type": "boolean", "description": "Wait for completion; default false for validate."},
           "wait_seconds": {"type": "number",
                            "description": "With wait=true, maximum seconds to wait for completion before returning a job id to poll (remote poll budget capped at 25s; local fallback runs inline)."}},
          ["repo_path"]),
    _tool("explain",
          "Show the resolved build plan for a repo without submitting a job: source, adapter, image, "
          "cmd (with setup/workdir folded in), install, cache, artifacts, needs, timeout, "
          "test_summary, plan advice and worker preflight (image/derived-image availability). "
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
           "env": {"type": "object", "additionalProperties": {"type": "string"}},
           "services": {"type": "array", "items": {"type": "object"}},
           "install": {"type": "array", "items": {"type": "string"}},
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
           "repo_path": {"type": "string", "description": "Canonical checkout path to filter by."},
           "state": {"type": "string", "description": "For example queued, running, local, done, failed."},
           "host": {"type": "string"},
           "since": {"type": "number", "description": "Only jobs created at/after this Unix timestamp."}},
          []),
    _tool("logs", "Read the log for a job; use optional tail to return only the last N lines.",
          {"job_id": {"type": "string"},
           "tail": {"type": "integer", "description": "Return only the last N lines (positive)."}},
          ["job_id"]),
    _tool("cancel", "Cancel a queued or running job.",
          {"job_id": {"type": "string"}}, ["job_id"]),
    _tool("retry",
          "Re-queue a finished (done/failed/cancelled) job. Optional `install` commands are "
          "appended; `fix: true` applies the failure's suggested install commands.",
          {"job_id": {"type": "string"},
           "install": {"type": "array", "items": {"type": "string"}},
           "fix": {"type": "boolean"}}, ["job_id"]),
    _tool("ack_cancel", "Acknowledge cancellation after confirming the old worker is dead.",
          {"job_id": {"type": "string"}}, ["job_id"]),
    _tool("hosts", "List worker hosts and their state.", {}, []),
    _tool("images", "List default worker images and the commands that auto-select them.", {},
          []),
]


def _text(payload, is_error=False):
    result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
    if is_error:
        result["isError"] = True
    return result


def _job_payload(job):
    if isinstance(job, dict):
        return {key: value for key, value in job.items() if not key.startswith("_")}
    return job


def _job_summary(job):
    if not isinstance(job, dict):
        return job
    keys = ("id", "repo", "repo_path", "state", "host", "exit_code", "duration", "error", "cache_hit",
            "elapsed", "created", "updated", "timings", "test_summary", "artifacts", "failure")
    out = {key: job[key] for key in keys if key in job}
    state = job.get("state")
    if state:
        terminal = state in ("done", "failed", "cancelled")
        placement = job.get("placement") or (
            "cache" if job.get("cache_hit") else
            (job.get("host") or ("local" if state == "local" else "queue")))
        out["placement"] = placement
        out["terminal"] = terminal
        out["cancellable"] = not terminal and placement not in ("local", "cache")
        if state == "queued":
            out["queued_reason"] = job.get("queue_reason") or (
                "no eligible worker is free; call hosts() and check requested where")
        elif state == "pending_sync":
            out["queued_reason"] = "waiting for the worker to sync the checkout"
        out["next"] = "logs" if terminal else "poll"
    return out


def _run_bounded(run_job, args, kwargs, wait_seconds):
    """Run a blocking submit with a bounded wait, continuing in the background.

    Real submissions use a detached ``dispatch.follow`` process so sync and
    local execution survive the bridge. Monkeypatched/test runners use the
    in-process daemon-thread fallback. If the wait budget expires, return the
    last submitted job snapshot while follow work finishes and posts results.
    """
    if not kwargs.get("blocking") or wait_seconds is None:
        return run_job(*args, **kwargs)
    if run_job is _DEFAULT_RUN_JOB and os.name == "posix":
        return _run_detached(args[1], kwargs, wait_seconds)
    submitted = {}
    submitted_event = threading.Event()
    result = {}
    done = threading.Event()

    def on_submitted(job):
        submitted.update(job)
        submitted_event.set()

    def target():
        try:
            result["value"] = run_job(*args, **dict(kwargs, on_submitted=on_submitted))
        except BaseException as exc:
            result["error"] = exc
        finally:
            done.set()

    threading.Thread(target=target, daemon=True).start()
    if done.wait(timeout=float(wait_seconds)):
        if "error" in result:
            raise result["error"]
        return result["value"]
    while not submitted_event.wait(timeout=0.05):
        if done.is_set():
            break
    if done.is_set():
        if "error" in result:
            raise result["error"]
        return result["value"]
    return submitted, 202


def _run_detached(repo_path, kwargs, wait_seconds):
    """Run the blocking submit in a detached process that survives the bridge."""
    spec = dict(kwargs, repo_path=repo_path)
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "dispatch.follow"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, start_new_session=True, env=os.environ.copy())
    try:
        proc.stdin.write(json.dumps(spec))
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    events = queue.Queue()

    def read_events():
        try:
            for line in proc.stdout:
                try:
                    events.put(json.loads(line))
                except ValueError:
                    continue
        except (OSError, ValueError):
            pass
        finally:
            events.put({"type": "eof"})

    def reap():
        proc.wait()

    threading.Thread(target=read_events, daemon=True).start()
    threading.Thread(target=reap, daemon=True).start()
    submitted = None

    def handle(event):
        nonlocal submitted
        kind = event.get("type")
        if kind == "submitted":
            submitted = event.get("job")
            return None
        if kind == "result":
            return event.get("job"), event.get("status", 202)
        if kind == "error":
            raise RuntimeError(event.get("error", "background job failed"))
        return None

    def take_event(timeout):
        try:
            return events.get(timeout=timeout)
        except queue.Empty:
            return None

    deadline = time.monotonic() + float(wait_seconds)
    eof = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        event = take_event(remaining)
        if event is None:
            break
        if event.get("type") == "eof":
            eof = True
            break
        handled = handle(event)
        if handled is not None:
            return handled
    if submitted is not None:
        return submitted, 202
    if eof:
        raise RuntimeError("background worker exited before submitting the job")
    while True:
        event = take_event(DETACHED_SUBMIT_GRACE)
        if event is None:
            raise RuntimeError("background submit timed out")
        if event.get("type") == "eof":
            raise RuntimeError("background worker exited before submitting the job")
        handled = handle(event)
        if handled is not None:
            return handled
        if submitted is not None:
            return submitted, 202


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
        wait_seconds = args.get("wait_seconds") if name != "explain" else None
        if wait_seconds is not None:
            if (isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float))
                    or not math.isfinite(float(wait_seconds)) or float(wait_seconds) < 0):
                raise ValueError("wait_seconds must be a non-negative number")
            if not wait:
                raise ValueError("wait_seconds requires wait=true")
        if wait:
            wait_seconds = MCP_WAIT_SECONDS_MAX if wait_seconds is None else min(
                float(wait_seconds), MCP_WAIT_SECONDS_MAX)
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
            env=args.get("env"),
            services=args.get("services"),
            install=args.get("install"),
            default_where="remote" if validate else "auto",
            default_timeout=1800 if validate else 600,
            default_needs=["linux"] if validate else (),
        )
        if wait and resolved.get("where") == "auto":
            # Keep a bounded wait from turning into an inline local build.
            resolved["where"] = "remote"
        if name == "explain":
            payload = {"plan": profiles.redact_plan(resolved)}
            advice = preflight.plan_advice(repo_path, resolved)
            if advice:
                payload["advice"] = advice
            hosts_code, hosts_body = http("GET", "/v1/hosts")
            if (hosts_code == 200 and isinstance(hosts_body, dict)
                    and isinstance(hosts_body.get("hosts"), list)):
                payload["preflight"] = preflight.preflight_plan(
                    resolved, hosts_body["hosts"])
            return _text(payload)
        run_kwargs = {
            "cmd": resolved["cmd"],
            "image": resolved["image"],
            "needs": resolved["needs"],
            "where": resolved["where"],
            "caches": resolved["caches"],
            "artifacts": resolved["artifacts"],
            "idempotency_key": args.get("idempotency_key"),
            "cpus": resolved["cpus"],
            "memory_mb": resolved["memory_mb"],
            "env": resolved.get("env", {}),
            "services": resolved.get("services", []),
            "install": resolved.get("install", []),
            "timeout": int(resolved["timeout"]),
            "host": resolved["host"],
            "blocking": wait,
            "wait_seconds": None if wait_seconds is None else float(wait_seconds),
        }
        job, code = _run_bounded(
            job_runner.run_job, (http, repo_path), run_kwargs,
            None if wait_seconds is None else float(wait_seconds))
        return _text({"status": code, "job": _job_summary(job)},
                     is_error=code >= 400 or not isinstance(job, dict))
    if name == "status":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        code, data = http("GET", "/v1/jobs/" + arguments["job_id"])
        if code == 200 and isinstance(data, dict):
            data = _job_summary(data)
        return _text({"status": code, "job": data}, is_error=code != 200 or not isinstance(data, dict))
    if name == "jobs":
        limit = arguments.get("limit", 10)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
            raise ValueError("limit must be an integer between 1 and 100")
        filters = {}
        for field in ("repo", "repo_path", "state", "host"):
            value = arguments.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError("%s must be a string" % field)
            if value:
                filters[field] = value
        since = arguments.get("since")
        if since is not None:
            if (isinstance(since, bool) or not isinstance(since, (int, float))
                    or not math.isfinite(float(since))):
                raise ValueError("since must be a number")
            filters["since"] = str(since)
        query = {"sort": "created", "order": "desc", "limit": str(limit), **filters}
        code, data = http("GET", "/v1/jobs?" + urlencode(query))
        if code != 200 or not isinstance(data, dict):
            return _text({"status": code, "jobs": [],
                          "error": data.get("error") if isinstance(data, dict) else str(data)},
                         is_error=True)
        jobs = [job for job in data.get("jobs", [])
                if isinstance(job, dict) and all(
                    (float(job.get("created") or 0) >= float(value) if field == "since"
                     else job.get(field) == value)
                    for field, value in filters.items())]
        jobs.sort(key=lambda job: (float(job.get("created") or 0), str(job.get("id") or "")),
                  reverse=True)
        listed = [_job_summary(job) for job in jobs[:limit]]
        total = data.get("total_matching")
        if not isinstance(total, int) or isinstance(total, bool):
            total = len(jobs)
        return _text({"status": code, "jobs": listed, "count": len(listed),
                      "total_matching": total})
    if name == "logs":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        tail = arguments.get("tail")
        if tail is not None and (isinstance(tail, bool) or not isinstance(tail, int) or tail < 1):
            raise ValueError("tail must be a positive integer")
        code, data = http("GET", "/v1/jobs/" + arguments["job_id"])
        if code != 200 or not isinstance(data, dict):
            return _text({"status": code, "job_id": arguments["job_id"],
                          "error": data.get("error") if isinstance(data, dict) else str(data)},
                         is_error=True)
        logs = data.get("logs") or ""
        truncated = False
        if tail is not None:
            lines = logs.splitlines(keepends=True)
            if len(lines) > tail:
                logs = "".join(lines[-tail:])
                truncated = True
        return _text({"status": code, "job_id": arguments["job_id"], "state": data.get("state"),
                      "logs": logs, "truncated": truncated,
                      "failure": data.get("failure")})
    if name == "cancel":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        code, data = http("DELETE", "/v1/jobs/" + arguments["job_id"])
        return _text({"status": code, "job": data}, is_error=code >= 400)
    if name == "retry":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        install = arguments.get("install")
        if install is not None:
            try:
                install = profiles.clean_install(install)
            except profiles.ProfileError as exc:
                raise ValueError(str(exc)) from None
        fix = arguments.get("fix", False)
        if not isinstance(fix, bool):
            raise ValueError("fix must be a boolean")
        job_id = arguments["job_id"]
        body = {}
        if fix:
            code, job = http("GET", "/v1/jobs/" + job_id)
            if code != 200 or not isinstance(job, dict):
                return _text({"status": code, "error": (
                    job.get("error") if isinstance(job, dict) else str(job))},
                    is_error=True)
            failure = job.get("failure") if isinstance(job.get("failure"), dict) else {}
            suggested = (failure.get("install")
                         if isinstance(failure.get("install"), list) else [])
            if not suggested:
                return _text({"status": 422,
                              "error": "no automatic fix is available for this job"},
                             is_error=True)
            install = list(install or [])
            for command in suggested:
                if command not in install:
                    install.append(command)
        if install:
            body["install"] = install
        code, data = http("POST", "/v1/jobs/%s/retry" % job_id, body)
        return _text({"status": code, "job": data}, is_error=code >= 400)
    if name == "ack_cancel":
        if not isinstance(arguments.get("job_id"), str) or not arguments["job_id"]:
            raise ValueError("job_id is required")
        code, data = http("POST", "/v1/jobs/%s/ack-cancel" % arguments["job_id"], {})
        job = _job_summary(data) if code == 200 and isinstance(data, dict) else data
        return _text({"status": code, "job": job},
                     is_error=code >= 400 or not isinstance(data, dict))
    if name == "hosts":
        code, data = http("GET", "/v1/hosts")
        return _text({"status": code, "hosts": data.get("hosts", []) if isinstance(data, dict) else []},
                     is_error=code != 200)
    if name == "images":
        payload = {"images": profiles.DEFAULT_IMAGES, "hosts": {}}
        code, data = http("GET", "/v1/hosts")
        if code == 200 and isinstance(data, dict) and isinstance(data.get("hosts"), list):
            for host in data["hosts"]:
                if not isinstance(host, dict) or not isinstance(host.get("name"), str):
                    continue
                payload["hosts"][host["name"]] = {
                    "agent_version": host.get("agent_version") or "",
                    "features": host.get("features") if isinstance(host.get("features"), list) else [],
                    "disk_free_mb": host.get("disk_free_mb"),
                    "cache_used_mb": host.get("cache_used_mb"),
                    "images": host.get("images") if isinstance(host.get("images"), list) else [],
                }
        return _text(payload)
    raise ValueError("unknown tool %r" % name)


def _rpc_error(request_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _is_modern(request):
    params = request.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return isinstance(meta, dict) and PROTOCOL_META in meta


def _validate_modern(request):
    params = request.get("params")
    if not isinstance(params, dict):
        return {"code": -32602, "message": "modern requests require object params"}
    meta = params.get("_meta")
    if not isinstance(meta, dict) or PROTOCOL_META not in meta:
        return {"code": -32602, "message": "params._meta protocolVersion is required"}
    requested = meta.get(PROTOCOL_META)
    if requested not in SUPPORTED:
        return {"code": -32022, "message": "Unsupported protocol version",
                "data": {"supported": list(SUPPORTED), "requested": requested}}
    if not isinstance(meta.get(CAPS_META), dict):
        return {"code": -32602, "message": "params._meta clientCapabilities is required"}
    return None


def _complete(result):
    out = dict(result)
    out["resultType"] = "complete"
    meta = dict(out.get("_meta") or {})
    meta[SERVER_INFO_META] = {"name": "dispatch", "version": __version__}
    out["_meta"] = meta
    return out


def _cacheable(result):
    out = dict(result)
    out.setdefault("ttlMs", 0)
    out.setdefault("cacheScope", "private")
    return out


def _discover_result():
    return _complete({"supportedVersions": list(SUPPORTED),
                      "capabilities": {"tools": {}},
                      "ttlMs": 3600000, "cacheScope": "public"})


def _tools_call_response(request_id, params, http, modern=False):
    if not isinstance(params, dict):
        return _rpc_error(request_id, -32602, "params must be an object")
    name = params.get("name")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    try:
        result = call_tool(name, arguments, http)
    except (KeyError, TypeError, ValueError) as exc:
        return _rpc_error(request_id, -32602, str(exc))
    except Exception as exc:
        return _rpc_error(request_id, -32603, "internal error: %s" % exc)
    if modern:
        result = _complete(result)
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _empty_listing(method):
    return {"resources/list": {"resources": []},
            "resources/templates/list": {"resourceTemplates": []},
            "prompts/list": {"prompts": []}}[method]


def handle(request, http):
    if not isinstance(request, dict):
        return _rpc_error(None, -32600, "invalid request")
    method = request.get("method")
    request_id = request.get("id")
    if isinstance(method, str) and method.startswith("notifications/"):
        return None
    params = request.get("params") or {}
    modern = _is_modern(request) or method == "server/discover"
    if modern:
        error = _validate_modern(request)
        if error:
            return _rpc_error(request_id, error["code"], error["message"], error.get("data"))
        if method == "server/discover":
            return {"jsonrpc": "2.0", "id": request_id, "result": _discover_result()}
        if method in ("initialize", "ping"):
            return _rpc_error(request_id, -32601, "method not found: %s" % method)
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id,
                    "result": _complete(_cacheable({"tools": TOOLS}))}
        if method == "tools/call":
            return _tools_call_response(request_id, params, http, modern=True)
        if isinstance(method, str) and method in ("resources/list", "resources/templates/list",
                                                  "prompts/list"):
            return {"jsonrpc": "2.0", "id": request_id,
                    "result": _complete(_cacheable(_empty_listing(method)))}
        if request_id is None:
            return None
        return _rpc_error(request_id, -32601, "method not found: %s" % method)
    if not isinstance(params, dict):
        if method == "tools/call":
            return _rpc_error(request_id, -32602, "params must be an object")
        params = {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        return {"jsonrpc": "2.0", "id": request_id,
                "result": {"protocolVersion": requested if requested in LEGACY else LEGACY_PROTOCOL,
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "dispatch", "version": __version__},
                           "instructions": INSTRUCTIONS}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if isinstance(method, str) and method in ("resources/list", "resources/templates/list",
                                              "prompts/list"):
        return {"jsonrpc": "2.0", "id": request_id, "result": _empty_listing(method)}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        return _tools_call_response(request_id, params, http)
    return _rpc_error(request_id, -32601, "method not found")


def serve(stdin=None, stdout=None, http=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    base = os.environ.get("DISPATCH_URL", "http://127.0.0.1:8129").rstrip("/")
    token = os.environ.get("DISPATCH_TOKEN", "")
    http = http or (lambda method, path, body=None: http_json(
        method, base + path, body, token, timeout=MCP_HTTP_TIMEOUT))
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
    if "--version" in sys.argv[1:]:
        print(__version__)
        return
    serve()


if __name__ == "__main__":  # pragma: no cover
    main()
