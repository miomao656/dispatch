"""dispatch CLI: submit, sync, watch, cancel, retry, host management."""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import __version__, runner
from . import profile
from .runner import EXCLUDES, sync_tree, tree_id  # re-exported for callers/tests


def http_json(method, url, body=None, token="", headers=None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            if not raw:
                return response.status, {}
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        if not raw:
            return exc.code, {}
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"error": raw.decode("utf-8", "replace")[:300]}
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return 0, {"error": "manager unreachable: %s" % reason}


def _wait(client, job_id, timeout, interval=0.5):
    return runner.wait_job(client, job_id, timeout, interval=interval)


def _newest_source_mtime(package_dir):
    newest = 0.0
    for root, dirs, files in os.walk(package_dir):
        dirs[:] = [name for name in dirs if name != "__pycache__"]
        for name in files:
            if name.endswith((".py", ".html", ".svg")):
                newest = max(newest, os.path.getmtime(os.path.join(root, name)))
    return newest


def _running_bridges(ps_output, newest_mtime):
    bridges = []
    for line in ps_output.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        command = parts[6]
        if "dispatch.mcp" not in command and "dispatch-mcp" not in command:
            continue
        try:
            started = time.mktime(time.strptime(" ".join(parts[1:6]),
                                                "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        bridges.append({
            "pid": int(parts[0]),
            "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
            "stale": started < newest_mtime,
        })
    return bridges


def doctor_report(http, *, package_dir=None, ps_output=None, newest_mtime=None):
    """Check hub/local version agreement and stale long-lived MCP bridges."""
    package_dir = package_dir or os.path.dirname(os.path.abspath(__file__))
    newest = _newest_source_mtime(package_dir) if newest_mtime is None else newest_mtime
    if ps_output is None:
        try:
            ps_output = subprocess.run(
                ["ps", "-eo", "pid=,lstart=,command="],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            ps_output = ""
    bridges = _running_bridges(ps_output, newest)
    code, health = http("GET", "/healthz")
    hub_version = health.get("version") if isinstance(health, dict) and code == 200 else None
    error = None if code == 200 else (
        health.get("error") if isinstance(health, dict) else "hub unreachable")
    return {
        "version": __version__,
        "hub_version": hub_version,
        "hub_matches": hub_version == __version__,
        "error": error,
        "bridges": bridges,
        "stale_bridges": [bridge["pid"] for bridge in bridges if bridge["stale"]],
        "ok": code == 200 and hub_version == __version__
              and not any(bridge["stale"] for bridge in bridges),
    }


def cmd_doctor(http, **kwargs):
    report = doctor_report(http, **kwargs)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def _cli_env(entries):
    values = {}
    for entry in entries or []:
        if not isinstance(entry, str) or "=" not in entry:
            raise ValueError("--env must be KEY=VALUE")
        key, value = entry.split("=", 1)
        values[key] = value
    return profile.clean_env(values)


def _cli_services(entries):
    values = []
    for entry in entries or []:
        try:
            value = json.loads(entry)
        except (TypeError, ValueError):
            raise ValueError("--service must be a JSON object") from None
        if not isinstance(value, dict):
            raise ValueError("--service must be a JSON object")
        values.append(value)
    try:
        return profile.clean_services(values)
    except profile.ProfileError as exc:
        raise ValueError("invalid --service: %s" % exc) from None


def cmd_run(args, client, run_job_fn=None, local_runner=None):
    """Submit through the shared runner, printing the same lines as before."""
    needs = [n for n in (args.needs or "").split(",") if n]
    caches = [dict(zip(("path", "key"), c.split("=", 1))) for c in args.cache]
    env = _cli_env(getattr(args, "env", []))
    services = _cli_services(getattr(args, "service", []))
    install = profile.clean_install(getattr(args, "install", []))
    fn = run_job_fn or _runner_call
    spec = fn(
        client,
        args.repo,
        args.cmd,
        args.image,
        needs=needs,
        where=args.where,
        caches=caches,
        timeout=args.timeout,
        host=args.host,
        artifacts=args.artifact,
        idempotency_key=args.idempotency_key,
        cpus=args.cpus,
        memory_mb=args.memory_mb,
        env=env,
        services=services,
        install=install,
        sync=sync_tree,
        wait=_wait,
        local_runner=local_runner,
        tree=tree_id,
    )
    job, status = spec
    if status != 202:
        print(json.dumps(job), file=sys.stderr)
        return 2
    placement = job.get("_placement") or job.get("host") or (
        "local" if job.get("state") == "local" else
        ("cache" if job.get("cache_hit") else "queue"))
    print("job %s placement=%s" % (job["id"], placement))
    if job.get("cache_hit"):
        print(job.get("logs", ""))
        return job.get("exit_code") or 0
    print(job.get("logs", "")[-3000:])
    print("exit=%s state=%s cache_hit=%s attempts=%s"
          % (job.get("exit_code"), job.get("state"), job.get("cache_hit"),
             job.get("attempts")))
    exit_code = job.get("exit_code")
    if job.get("state") in ("failed", "cancelled"):
        return exit_code if isinstance(exit_code, int) and exit_code != 0 else 1
    return exit_code or 0


def _runner_call(*args, **kwargs):
    return runner.run_job(*args, **kwargs)


def cmd_validate(args, client, run_job_fn=None):
    """Resolve a repo plan and submit/queue it; prints the job JSON."""
    plan = profile.resolve(
        args.repo, image=args.image, where=args.where, host=args.host,
        timeout_s=args.timeout, default_where="remote", default_timeout=1800,
        default_needs=["linux"])
    fn = run_job_fn or _runner_call
    job, status = fn(
        client, args.repo, plan["cmd"], plan["image"],
        needs=plan["needs"], where=plan["where"], caches=plan["caches"],
        timeout=plan["timeout"], host=plan["host"], artifacts=plan["artifacts"],
        cpus=plan["cpus"], memory_mb=plan["memory_mb"], sync=sync_tree,
        wait=_wait, tree=tree_id, blocking=args.wait,
        env=plan.get("env", {}), services=plan.get("services", []),
        install=plan.get("install", []))
    if status != 202:
        print(json.dumps(job), file=sys.stderr)
        return 2
    print(json.dumps(job, indent=2))
    return 0


def main(argv=None, client=None):
    parser = argparse.ArgumentParser(prog="dispatch", description="agentic task runner manager CLI")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--url", default=os.environ.get("DISPATCH_URL", "http://127.0.0.1:8129"))
    parser.add_argument("--token", default=os.environ.get("DISPATCH_TOKEN", ""))
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="submit a job, sync the tree and wait")
    run.add_argument("--repo", required=True)
    run.add_argument("--image", required=True)
    run.add_argument("--host", help="prefer this worker while healthy; stale/offline "
                                    "falls through to a live worker or local fallback")
    run.add_argument("--needs", default="linux")
    run.add_argument("--where", default="auto", choices=["auto", "local", "remote"],
                     help="auto falls back to local when no worker can take the job; "
                          "remote queues instead")
    run.add_argument("--timeout", type=int, default=600)
    run.add_argument("--cache", action="append", default=[], metavar="PATH=KEY")
    run.add_argument("--artifact", action="append", default=[], metavar="GLOB",
                     help="relative file/directory glob to return as a tar.gz artifact")
    run.add_argument("--idempotency-key",
                     help="dedupe key; a repeat submit returns the existing job")
    run.add_argument("--cpus", type=float, help="container CPU limit")
    run.add_argument("--memory-mb", type=int, help="container memory limit in MiB")
    run.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                     help="job environment variable; repeatable")
    run.add_argument("--service", action="append", default=[], metavar="JSON",
                     help="Docker sidecar as a JSON object; repeatable")
    run.add_argument("--install", action="append", default=[], metavar="CMD",
                     help="root dependency-install shell command baked into a "
                          "cached worker image; repeatable")
    run.add_argument("cmd", nargs=argparse.REMAINDER)

    for name in ("status", "logs", "cancel", "retry", "ack-cancel", "drain", "undrain",
                 "host-rotate", "host-remove"):
        sub.add_parser(name).add_argument("target")
    sub.add_parser("jobs")
    sub.add_parser("metrics")
    sub.add_parser("hosts")
    sub.add_parser("images")
    sub.add_parser("doctor", help="check hub/local versions and stale MCP bridges")
    explain = sub.add_parser("explain", help="print the resolved build plan")
    explain.add_argument("--repo", required=True)
    explain.add_argument("--image")
    explain.add_argument("--where", choices=["auto", "local", "remote"])
    explain.add_argument("--host")
    explain.add_argument("--timeout", type=int)
    validate = sub.add_parser("validate", help="validate a repo using its build plan")
    validate.add_argument("--repo", required=True)
    validate.add_argument("--wait", action="store_true", help="wait for the final job/log")
    validate.add_argument("--image")
    validate.add_argument("--where", choices=["auto", "local", "remote"])
    validate.add_argument("--host")
    validate.add_argument("--timeout", type=int)
    add = sub.add_parser("host-add")
    add.add_argument("name")
    add.add_argument("--slots", type=int, default=1)
    add.add_argument("--labels", default="linux")
    add.add_argument("--uid", type=int, default=1000)
    add.add_argument("--ssh-host", default="",
                     help="SSH target for sync (hostname/IP or user@host)")
    add.add_argument("--workspace-root", default="")

    args = parser.parse_args(argv)
    http = client or (lambda method, path, body=None: http_json(
        method, args.url.rstrip("/") + path, body, args.token))
    if args.command == "run":
        args.cmd = [c for c in args.cmd if c != "--"]
        return cmd_run(args, http)
    if args.command == "explain":
        plan = profile.resolve(
            args.repo, image=args.image, where=args.where, host=args.host,
            timeout_s=args.timeout, default_where="remote", default_timeout=1800,
            default_needs=["linux"])
        print(json.dumps(profile.redact_plan(plan), indent=2))
        return 0
    if args.command == "validate":
        return cmd_validate(args, http)
    if args.command == "images":
        print(json.dumps({"images": profile.DEFAULT_IMAGES,
                          "adapters": {name: spec["image"] for name, spec in profile.ADAPTERS.items()}},
                         indent=2))
        return 0
    if args.command == "doctor":
        doctor_http = http if client is not None else (
            lambda method, path, body=None: http_json(
                method, args.url.rstrip("/") + path, body, args.token, timeout=10))
        return cmd_doctor(doctor_http)
    if args.command == "status":
        _, data = http("GET", "/v1/jobs/" + args.target)
        print(json.dumps(data, indent=2))
        return 0
    if args.command == "logs":
        _, data = http("GET", "/v1/jobs/" + args.target)
        print(data.get("logs", ""))
        return 0
    if args.command == "cancel":
        code, data = http("DELETE", "/v1/jobs/" + args.target)
        print(code, data.get("state") or data)
        return 0 if code == 200 else 1
    if args.command == "retry":
        code, data = http("POST", "/v1/jobs/%s/retry" % args.target, {})
        print(code, data.get("state") or data)
        return 0 if code == 200 else 1
    if args.command == "ack-cancel":
        code, data = http("POST", "/v1/jobs/%s/ack-cancel" % args.target, {})
        print(code, data.get("state") or data)
        return 0 if code == 200 else 1
    if args.command in ("drain", "undrain"):
        code, data = http("POST", "/v1/hosts/%s/%s" % (args.target, args.command), {})
        print(code, data.get("status") or data)
        return 0 if code == 200 else 1
    if args.command == "host-rotate":
        code, data = http("POST", "/v1/hosts/%s/rotate" % args.target, {})
        print(code, json.dumps(data, indent=2))
        return 0 if code == 200 else 1
    if args.command == "host-remove":
        code, data = http("DELETE", "/v1/hosts/" + args.target)
        print(code, data)
        return 0 if code == 200 else 1
    if args.command == "jobs":
        code, data = http("GET", "/v1/jobs")
        print(json.dumps(data, indent=2))
        return 0 if code == 200 else 1
    if args.command == "metrics":
        code, data = http("GET", "/v1/metrics")
        print(data if isinstance(data, str) else json.dumps(data, indent=2))
        return 0 if code == 200 else 1
    if args.command == "hosts":
        _, data = http("GET", "/v1/hosts")
        print(json.dumps(data, indent=2))
        return 0
    if args.command == "host-add":
        code, data = http("POST", "/v1/hosts",
                          {"name": args.name, "slots": args.slots,
                           "labels": [x for x in args.labels.split(",") if x],
                           "uid": args.uid, "ssh_host": args.ssh_host,
                           "workspace_root": args.workspace_root})
        print(code, json.dumps(data, indent=2))
        return 0 if code == 201 else 1
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
