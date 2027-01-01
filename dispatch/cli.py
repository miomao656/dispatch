"""dispatch CLI: submit, sync, watch, cancel, retry, host management."""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import __version__, preflight, runner
from . import profile
from .runner import EXCLUDES, sync_job_lock, sync_tree, tree_id  # re-exported for callers/tests

TERMINAL_STATES = ("done", "failed", "cancelled")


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


def _bridge_parent_label(command):
    lowered = (command or "").lower()
    if "deepseek harness" in lowered or "/dsh" in lowered:
        return "dsh"
    if "next-server" in lowered or "pi-web" in lowered:
        return "pi-web"
    if "dispatch" in lowered and "mcp" in lowered:
        return "dispatch"
    tokens = (command or "").split()
    return os.path.basename(tokens[0]) if tokens else "unknown"


def _running_bridges(ps_output, newest_mtime):
    bridges = []
    process_map = {}
    rows = []
    for line in ps_output.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        try:
            pid = int(parts[0])
            parent_pid = int(parts[1])
        except ValueError:
            continue
        process_map[pid] = parts[7]
        rows.append((pid, parent_pid, parts[2:7], parts[7]))
    for pid, parent_pid, started_parts, command in rows:
        if "dispatch.mcp" not in command and "dispatch-mcp" not in command:
            continue
        try:
            started = time.mktime(time.strptime(" ".join(started_parts),
                                                "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        parent_command = process_map.get(parent_pid, "")
        bridges.append({
            "pid": pid,
            "parent_pid": parent_pid,
            "parent": _bridge_parent_label(parent_command),
            "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
            "stale": started < newest_mtime,
        })
    return bridges


def _worker_warnings(hosts, hub_version):
    warnings = []
    for host in hosts:
        if not isinstance(host, dict):
            continue
        name = str(host.get("name") or "")
        version = str(host.get("agent_version") or "")
        features = host.get("features") if isinstance(host.get("features"), list) else []
        issues = []
        if not version:
            issues.append("agent version unknown (upgrade worker to 2.5.0+)")
        elif hub_version and version != hub_version:
            issues.append("agent %s != hub %s" % (version, hub_version))
        if host.get("backend") == "docker" and "install" not in features:
            issues.append("missing install feature (upgrade worker to 2.5.0+)")
        if issues:
            warnings.append({"host": name, "agent_version": version, "issues": issues})
    return warnings


def doctor_report(http, *, package_dir=None, ps_output=None, newest_mtime=None):
    """Check versions, stale MCP bridges, and worker agent versions/features."""
    package_dir = package_dir or os.path.dirname(os.path.abspath(__file__))
    newest = _newest_source_mtime(package_dir) if newest_mtime is None else newest_mtime
    if ps_output is None:
        try:
            ps_output = subprocess.run(
                ["ps", "-eo", "pid=,ppid=,lstart=,command="],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            ps_output = ""
    bridges = _running_bridges(ps_output, newest)
    code, health = http("GET", "/healthz")
    hub_version = health.get("version") if isinstance(health, dict) and code == 200 else None
    error = None if code == 200 else (
        health.get("error") if isinstance(health, dict) else "hub unreachable")
    workers = []
    worker_warnings = []
    if code == 200:
        hosts_code, hosts_body = http("GET", "/v1/hosts")
        if hosts_code == 200 and isinstance(hosts_body, dict):
            hosts = hosts_body.get("hosts")
            if isinstance(hosts, list):
                worker_warnings = _worker_warnings(hosts, hub_version)
                workers = [{
                    "name": host.get("name"),
                    "agent_version": host.get("agent_version") or "",
                    "features": host.get("features") if isinstance(host.get("features"), list) else [],
                } for host in hosts if isinstance(host, dict)]
    return {
        "version": __version__,
        "hub_version": hub_version,
        "hub_matches": hub_version == __version__,
        "error": error,
        "bridges": bridges,
        "stale_bridges": [bridge["pid"] for bridge in bridges if bridge["stale"]],
        "workers": workers,
        "worker_warnings": worker_warnings,
        "ok": code == 200 and hub_version == __version__
              and not any(bridge["stale"] for bridge in bridges)
              and not worker_warnings,
    }


def cmd_doctor(http, fix=False, **kwargs):
    report = doctor_report(http, **kwargs)
    fixed = []
    if fix and report["stale_bridges"]:
        for pid in report["stale_bridges"]:
            try:
                os.kill(pid, signal.SIGTERM)
                fixed.append(pid)
            except OSError:
                continue
        if fixed:
            time.sleep(0.5)
            report = doctor_report(http, **kwargs)
    report["fixed_bridges"] = fixed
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
    """Resolve a build plan (if present), then submit through the shared runner."""
    raw_needs = getattr(args, "needs", None)
    needs = (None if raw_needs is None
             else [n for n in (raw_needs or "").split(",") if n])
    raw_cache = getattr(args, "cache", None)
    caches = (None if raw_cache is None else
              [dict(zip(("path", "key"), c.split("=", 1))) for c in raw_cache])
    raw_env = getattr(args, "env", None)
    env = None if raw_env is None else _cli_env(raw_env)
    raw_service = getattr(args, "service", None)
    services = None if raw_service is None else _cli_services(raw_service)
    raw_install = getattr(args, "install", None)
    install = None if raw_install is None else profile.clean_install(raw_install)
    raw_artifact = getattr(args, "artifact", None)
    artifacts = None if raw_artifact is None else list(raw_artifact)
    cmd = list(getattr(args, "cmd", None) or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    plan = profile.resolve(
        args.repo, cmd=cmd or None, image=getattr(args, "image", None),
        where=getattr(args, "where", None), host=getattr(args, "host", None),
        timeout_s=getattr(args, "timeout", None), caches=caches,
        artifacts=artifacts, needs=needs, cpus=getattr(args, "cpus", None),
        memory_mb=getattr(args, "memory_mb", None), env=env, services=services,
        install=install, default_where="auto", default_timeout=600,
        default_needs=["linux"])
    fn = run_job_fn or _runner_call
    spec = fn(
        client,
        args.repo,
        plan["cmd"],
        plan["image"],
        needs=plan["needs"],
        where=plan["where"],
        caches=plan["caches"],
        timeout=plan["timeout"],
        host=plan["host"],
        artifacts=plan["artifacts"],
        idempotency_key=getattr(args, "idempotency_key", None),
        cpus=plan["cpus"],
        memory_mb=plan["memory_mb"],
        env=plan.get("env", {}),
        services=plan.get("services", []),
        install=plan.get("install", []),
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
    cmd = getattr(args, "cmd", None) or None
    if cmd and cmd[0] == "--":
        cmd = cmd[1:] or None
    plan = profile.resolve(
        args.repo, cmd=cmd, image=args.image, where=args.where, host=args.host,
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


def _http_hosts(http):
    try:
        code, body = http("GET", "/v1/hosts")
    except Exception:
        return None
    if code == 200 and isinstance(body, dict) and isinstance(body.get("hosts"), list):
        return body["hosts"]
    return None


def cmd_explain(args, http):
    plan = profile.resolve(
        args.repo, image=args.image, where=args.where, host=args.host,
        timeout_s=args.timeout, default_where="remote", default_timeout=1800,
        default_needs=["linux"])
    output = profile.redact_plan(plan)
    output["advice"] = preflight.plan_advice(args.repo, plan)
    hosts = _http_hosts(http)
    if hosts is not None:
        output["preflight"] = preflight.preflight_plan(plan, hosts)
    print(json.dumps(output, indent=2))
    return 0


def cmd_images(args, http):
    data = {
        "images": profile.DEFAULT_IMAGES,
        "adapters": {name: spec["image"] for name, spec in profile.ADAPTERS.items()},
        "hosts": {},
    }
    hosts = _http_hosts(http)
    if hosts is not None:
        for host in hosts:
            if not isinstance(host, dict):
                continue
            name = host.get("name")
            if getattr(args, "host", None) and name != args.host:
                continue
            if not name:
                continue
            data["hosts"][name] = {
                "agent_version": host.get("agent_version") or "",
                "features": host.get("features") if isinstance(host.get("features"), list) else [],
                "disk_free_mb": host.get("disk_free_mb"),
                "cache_used_mb": host.get("cache_used_mb"),
                "images": host.get("images") if isinstance(host.get("images"), list) else [],
            }
    if getattr(args, "host", None) and hosts is not None and not data["hosts"]:
        print(json.dumps({"error": "unknown host %s" % args.host}), file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2))
    return 0


def cmd_prepare(args, http, run_job_fn=None):
    plan = profile.resolve(
        args.repo, default_where="remote", default_timeout=1800, default_needs=["linux"])
    if not plan.get("install"):
        print(json.dumps({"prepared": False, "repo": args.repo,
                          "reason": "no install steps in plan"}, indent=2))
        return 0
    fn = run_job_fn or _runner_call
    job, status = fn(
        http, args.repo, ["sh", "-c", "true"], plan["image"],
        needs=plan["needs"], where="remote", caches=[], timeout=600,
        artifacts=[], env=plan.get("env", {}), install=plan.get("install", []),
        sync=sync_tree, wait=_wait, tree=tree_id, blocking=True)
    ok = (status == 202 and isinstance(job, dict)
          and job.get("state") == "done" and job.get("exit_code") == 0)
    print(json.dumps({"prepared": ok, "repo": args.repo,
                      "job": job if isinstance(job, dict) else job}, indent=2))
    return 0 if ok else 1


def cmd_watch(args, client, clock=time.time, sleep=time.sleep, interval=0.5, max_wait=None):
    job_id = args.target
    limit = getattr(args, "timeout", None) if max_wait is None else max_wait
    deadline = clock() + limit if limit is not None else None
    seen = 0
    last_state = None
    while True:
        code, job = client("GET", "/v1/jobs/" + job_id)
        if code != 200 or not isinstance(job, dict):
            print(json.dumps(job) if isinstance(job, dict) else str(job), file=sys.stderr)
            return 1
        logs = job.get("logs") or ""
        if len(logs) < seen:
            seen = 0
        if len(logs) > seen:
            sys.stdout.write(logs[seen:])
            sys.stdout.flush()
            seen = len(logs)
        state = job.get("state")
        if state != last_state:
            if state in TERMINAL_STATES:
                print("\n[%s] exit=%s duration=%s" % (
                    state, job.get("exit_code"), job.get("duration")), file=sys.stderr)
            elif last_state is not None:
                print("\n[state=%s]" % state, file=sys.stderr)
            last_state = state
        if state in TERMINAL_STATES:
            failure = job.get("failure")
            if isinstance(failure, dict) and (failure.get("hint") or failure.get("summary")):
                print("[failure] %s — %s" % (
                    failure.get("summary", ""), failure.get("hint", "")), file=sys.stderr)
            exit_code = job.get("exit_code")
            if state == "done":
                return 0
            return exit_code if isinstance(exit_code, int) and exit_code != 0 else 1
        if deadline is not None and clock() >= deadline:
            print("\n[watch] timed out; job is still %s" % state, file=sys.stderr)
            return 124
        sleep(interval)


def cmd_retry(args, client, sync=None, wait_fn=None, clock=time.time,
              sleep=time.sleep, poll_interval=0.2, sync_wait=15.0):
    job_id = args.target
    install = list(getattr(args, "install", None) or [])
    if getattr(args, "fix", False):
        code, job = client("GET", "/v1/jobs/" + job_id)
        if code != 200 or not isinstance(job, dict):
            print(json.dumps(job) if isinstance(job, dict) else str(job), file=sys.stderr)
            return 1
        failure = job.get("failure") if isinstance(job.get("failure"), dict) else {}
        suggested = failure.get("install") if isinstance(failure.get("install"), list) else []
        if not suggested:
            print("no automatic fix is available for job %s" % job_id, file=sys.stderr)
            return 2
        for command in suggested:
            if command not in install:
                install.append(command)
    body = {"install": install} if install else {}
    code, data = client("POST", "/v1/jobs/%s/retry" % job_id, body)
    if code != 200 or not isinstance(data, dict):
        print(json.dumps(data) if isinstance(data, dict) else str(data), file=sys.stderr)
        return 1
    current = data
    local_repo = current.get("repo_path") if isinstance(current.get("repo_path"), str) else ""
    should_sync = (not getattr(args, "no_sync", False) and local_repo
                   and os.path.isdir(local_repo))
    if should_sync:
        deadline = clock() + sync_wait
        while current.get("state") == "queued" and clock() < deadline:
            sleep(poll_interval)
            code, current = client("GET", "/v1/jobs/" + job_id)
            if code != 200 or not isinstance(current, dict):
                print(json.dumps(current) if isinstance(current, dict) else str(current),
                      file=sys.stderr)
                return 1
        if current.get("state") == "pending_sync":
            try:
                with sync_job_lock(job_id):
                    code, latest = client("GET", "/v1/jobs/" + job_id)
                    if code != 200 or not isinstance(latest, dict):
                        print(json.dumps(latest) if isinstance(latest, dict) else str(latest),
                              file=sys.stderr)
                        return 1
                    current = latest
                    if current.get("state") == "pending_sync":
                        (sync or sync_tree)(local_repo,
                                            current.get("ssh_host") or current.get("host"),
                                            current["workspace"])
                        code, ready = client("POST", "/v1/jobs/%s/ready" % job_id,
                                             {"workspace": current["workspace"]})
                        if code == 200 and isinstance(ready, dict):
                            current = ready
            except Exception as exc:
                print("sync failed: %s" % exc, file=sys.stderr)
                return 1
    if getattr(args, "wait", False):
        current = (wait_fn or _wait)(client, job_id, 3600)
    elif current.get("state") in ("queued", "pending_sync") and not should_sync:
        print("job %s was requeued; start `dispatch sync-agent` on the checkout host "
              "to sync it for the worker" % job_id, file=sys.stderr)
    print(json.dumps(current, indent=2) if isinstance(current, dict) else current)
    if getattr(args, "wait", False) and isinstance(current, dict):
        state = current.get("state")
        exit_code = current.get("exit_code")
        if state == "done":
            return 0
        if state in ("failed", "cancelled"):
            return exit_code if isinstance(exit_code, int) and exit_code != 0 else 1
        return 1
    return 0


def cmd_sync_agent(args, http, sync=None, clock=time.time, sleep=time.sleep,
                   max_cycles=None):
    sync_fn = sync or sync_tree
    roots = [os.path.realpath(os.path.expanduser(root))
             for root in (getattr(args, "root", None) or [])]
    failed = {}
    cycles = 0
    interval = float(getattr(args, "interval", 2.0))
    while True:
        code, data = http("GET", "/v1/jobs?state=pending_sync")
        jobs = data.get("jobs") if code == 200 and isinstance(data, dict) else []
        if not isinstance(jobs, list):
            jobs = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            job_id = job.get("id")
            repo_path = job.get("repo_path") or ""
            host = job.get("ssh_host") or job.get("host")
            workspace = job.get("workspace")
            if not job_id or not repo_path or not host or not workspace:
                continue
            real = os.path.realpath(repo_path)
            if not os.path.isdir(real):
                continue
            if roots and not any(real == root or real.startswith(root + os.sep)
                                 for root in roots):
                continue
            now = clock()
            previous = failed.get(job_id)
            if previous and now - previous[0] < 30:
                continue
            try:
                with sync_job_lock(job_id):
                    code, current = http("GET", "/v1/jobs/" + job_id)
                    if code != 200 or not isinstance(current, dict):
                        detail = (current.get("error") if isinstance(current, dict)
                                  else current)
                        raise RuntimeError("job refresh failed: %s" % detail)
                    if current.get("state") != "pending_sync":
                        failed.pop(job_id, None)
                        continue
                    sync_fn(real, current.get("ssh_host") or current.get("host") or host,
                            current.get("workspace") or workspace)
                    ready_code, ready_body = http(
                        "POST", "/v1/jobs/%s/ready" % job_id,
                        {"workspace": current.get("workspace") or workspace})
                    if ready_code != 200:
                        detail = (ready_body.get("error") if isinstance(ready_body, dict)
                                  else ready_body)
                        raise RuntimeError("ready failed: %s" % detail)
                failed.pop(job_id, None)
            except Exception as exc:
                failed[job_id] = (now, str(exc))
                print("sync-agent: %s: %s" % (job_id, exc), file=sys.stderr)
        cycles += 1
        if getattr(args, "once", False) or (max_cycles is not None and cycles >= max_cycles):
            return 0
        sleep(interval)


def cmd_init(args):
    repo = os.path.abspath(args.repo)
    path = os.path.join(repo, ".dispatch", "build.json")
    plan = preflight.build_init_plan(repo)
    if plan is None:
        print("could not detect a supported project in %s" % repo, file=sys.stderr)
        return 1
    if getattr(args, "print_only", False):
        print(json.dumps(plan, indent=2))
        return 0
    if os.path.exists(path) and not getattr(args, "force", False):
        print("%s already exists; pass --force to overwrite" % path, file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(plan, indent=2) + "\n")
    print(json.dumps({"wrote": path, "plan": plan}, indent=2))
    return 0


def main(argv=None, client=None):
    parser = argparse.ArgumentParser(prog="dispatch", description="agentic task runner manager CLI")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--url", default=os.environ.get("DISPATCH_URL", "http://127.0.0.1:8129"))
    parser.add_argument("--token", default=os.environ.get("DISPATCH_TOKEN", ""))
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="submit a job, sync the tree and wait")
    run.add_argument("--repo", required=True)
    run.add_argument("--image",
                     help="worker image; defaults to the build plan or auto-detection")
    run.add_argument("--host", help="prefer this worker while healthy; stale/offline "
                                    "falls through to a live worker or local fallback")
    run.add_argument("--needs",
                     help="comma-separated worker labels; defaults to the plan or linux")
    run.add_argument("--where", choices=["auto", "local", "remote"],
                     help="auto falls back to local when no worker can take the job; "
                          "remote queues instead")
    run.add_argument("--timeout", type=int,
                     help="timeout in seconds; defaults to the plan or 600")
    run.add_argument("--cache", action="append", metavar="PATH=KEY")
    run.add_argument("--artifact", action="append", metavar="GLOB",
                     help="relative file/directory glob to return as a tar.gz artifact")
    run.add_argument("--idempotency-key",
                     help="dedupe key; a repeat submit returns the existing job")
    run.add_argument("--cpus", type=float, help="container CPU limit")
    run.add_argument("--memory-mb", type=int, help="container memory limit in MiB")
    run.add_argument("--env", action="append", metavar="KEY=VALUE",
                     help="job environment variable; repeatable")
    run.add_argument("--service", action="append", metavar="JSON",
                     help="Docker sidecar as a JSON object; repeatable")
    run.add_argument("--install", action="append", metavar="CMD",
                     help="root dependency-install shell command baked into a "
                          "cached worker image; repeatable")
    run.add_argument("cmd", nargs=argparse.REMAINDER)

    for name in ("status", "cancel", "ack-cancel", "drain", "undrain",
                 "host-rotate", "host-remove"):
        sub.add_parser(name).add_argument("target")
    logs = sub.add_parser("logs")
    logs.add_argument("target")
    logs.add_argument("-f", "--follow", action="store_true",
                      help="stream new log output until the job finishes")
    watch = sub.add_parser("watch", help="follow a job's log and state until it finishes")
    watch.add_argument("target")
    watch.add_argument("--timeout", type=float, default=None,
                       help="stop watching after this many seconds")
    retry = sub.add_parser("retry", help="re-queue a finished job, optionally with a fix")
    retry.add_argument("target")
    retry.add_argument("--install", action="append", metavar="CMD",
                       help="append a root install command before requeueing; repeatable")
    retry.add_argument("--fix", action="store_true",
                       help="apply the job failure's suggested install commands")
    retry.add_argument("--no-sync", action="store_true",
                       help="only requeue; leave syncing to dispatch sync-agent")
    retry.add_argument("--wait", action="store_true", help="wait for the retried job to finish")
    sub.add_parser("jobs")
    sub.add_parser("metrics")
    sub.add_parser("hosts")
    images = sub.add_parser("images", help="show built-in images and worker inventories")
    images.add_argument("--host", help="limit worker inventory output to one host")
    doctor = sub.add_parser("doctor", help="check versions, stale bridges and worker agents")
    doctor.add_argument("--fix", action="store_true", help="terminate stale MCP bridges")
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
    validate.add_argument("--cmd", nargs=argparse.REMAINDER,
                          help="override the plan command (place last)")
    prepare = sub.add_parser("prepare", help="prewarm the plan's derived dependency image")
    prepare.add_argument("--repo", required=True)
    init = sub.add_parser("init", help="write a starter .dispatch/build.json from project detection")
    init.add_argument("--repo", default=".")
    init.add_argument("--force", action="store_true")
    init.add_argument("--print", dest="print_only", action="store_true",
                      help="print the detected plan without writing it")
    sync_agent = sub.add_parser("sync-agent", help="sync pending_sync jobs from local checkouts")
    sync_agent.add_argument("--root", action="append", default=[],
                            help="only sync checkouts under this directory; repeatable")
    sync_agent.add_argument("--interval", type=float, default=2.0)
    sync_agent.add_argument("--once", action="store_true")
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
        return cmd_explain(args, http)
    if args.command == "validate":
        return cmd_validate(args, http)
    if args.command == "prepare":
        return cmd_prepare(args, http)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "sync-agent":
        return cmd_sync_agent(args, http)
    if args.command == "images":
        return cmd_images(args, http)
    if args.command == "doctor":
        doctor_http = http if client is not None else (
            lambda method, path, body=None: http_json(
                method, args.url.rstrip("/") + path, body, args.token, timeout=10))
        return cmd_doctor(doctor_http, fix=args.fix)
    if args.command == "status":
        _, data = http("GET", "/v1/jobs/" + args.target)
        print(json.dumps(data, indent=2))
        return 0
    if args.command == "logs":
        if args.follow:
            return cmd_watch(args, http)
        _, data = http("GET", "/v1/jobs/" + args.target)
        print(data.get("logs", ""))
        return 0
    if args.command == "watch":
        return cmd_watch(args, http)
    if args.command == "cancel":
        code, data = http("DELETE", "/v1/jobs/" + args.target)
        print(code, data.get("state") or data)
        return 0 if code == 200 else 1
    if args.command == "retry":
        return cmd_retry(args, http)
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
