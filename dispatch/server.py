"""HTTP control plane: queue, placement, leases, results, dashboard."""
import base64
import binascii
import json
import hashlib
import math
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__, scheduler
from .artifacts import parse_bundle
from .diagnose import diagnose_failure
from .profile import ProfileError, clean_env, clean_install, clean_services
from .store import TERMINAL, Store

DEFAULTS = {
    "lease_ttl": 60.0,
    "staleness": 30.0,
    "cache_ttl": 86400.0,
    "workspace_root": "/tmp/dispatch/ws",
    "token": "",
    "max_log_bytes": 1000000,
    "job_ttl": 7 * 86400,
    "stale_after": 900,
    "max_body_bytes": 1000000,
    "max_artifact_bytes": 25 * 1024 * 1024,
    "artifact_root": os.path.expanduser("~/.local/state/dispatch/artifacts"),
    "webhook_url": os.environ.get("DISPATCH_WEBHOOK_URL", ""),
}

SORT_FIELDS = ("created", "elapsed")
SORT_ORDERS = ("asc", "desc")
HOST_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
SSH_HOST_RE = re.compile(r"^[A-Za-z0-9._@:%\[\]-]+$")
SERVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
SERVICE_STATE_NAMES = {"starting", "ready", "unhealthy", "stopped", "failed"}
MAX_SERVICE_DETAIL = 1000


def _clean_ssh_host(value):
    """Return a safe SSH destination (hostname/IP/user@host), or None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or value.startswith("-") or not SSH_HOST_RE.fullmatch(value):
        return None
    return value


def _host_scope(ssh_host):
    """Return local when the worker's SSH target is the hub itself, else remote."""
    target = (ssh_host or "").rsplit("@", 1)[-1].strip().lower().strip("[]")
    local_names = {"localhost", "127.0.0.1", "::1"}
    try:
        local_names.add(socket.gethostname().lower())
    except OSError:  # pragma: no cover - hostname lookup fails on exotic hosts
        pass
    return "local" if target in local_names else "remote"


def _host_os(labels):
    labels = {str(label).lower() for label in labels}
    if "windows" in labels:
        return "windows"
    if labels & {"darwin", "macos"}:
        return "macos"
    if "linux" in labels:
        return "linux"
    return "unknown"


def _clean_host_name(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if HOST_NAME_RE.fullmatch(value) else None


def _clean_image(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if IMAGE_RE.fullmatch(value) else None


def _clean_inventory(value):
    """Validate a worker heartbeat inventory payload; None means 'not reported'."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("inventory must be an object")
    cleaned = {}
    version = value.get("agent_version", "")
    if not isinstance(version, str) or len(version) > 64:
        raise ValueError("inventory.agent_version must be a string of at most 64 chars")
    cleaned["agent_version"] = version.strip()
    features = value.get("features", [])
    if (not isinstance(features, list) or len(features) > 32
            or not all(isinstance(item, str) and item and len(item) <= 64
                       for item in features)):
        raise ValueError("inventory.features must be a list of short strings")
    cleaned["features"] = sorted(set(features))
    for key in ("disk_free_mb", "cache_used_mb"):
        metric = value.get(key)
        if metric is None:
            cleaned[key] = None
            continue
        if (isinstance(metric, bool) or not isinstance(metric, (int, float))
                or not math.isfinite(float(metric)) or metric < 0):
            raise ValueError("inventory.%s must be a non-negative number" % key)
        cleaned[key] = int(metric)
    images = value.get("images", [])
    if not isinstance(images, list) or len(images) > 200:
        raise ValueError("inventory.images must be a list of at most 200 objects")
    cleaned_images = []
    for item in images:
        if not isinstance(item, dict):
            raise ValueError("inventory.images entries must be objects")
        name = item.get("name")
        image_id = item.get("id", "")
        size = item.get("size_mb", 0)
        created = item.get("created", 0)
        last_used = item.get("last_used", 0)
        if not isinstance(name, str) or not name or len(name) > 256:
            raise ValueError("inventory image name must be a short string")
        if not isinstance(image_id, str) or len(image_id) > 128:
            raise ValueError("inventory image id must be a string")
        if (isinstance(size, bool) or not isinstance(size, (int, float))
                or not math.isfinite(float(size)) or size < 0):
            raise ValueError("inventory image size_mb must be non-negative")
        if (isinstance(created, bool) or not isinstance(created, (int, float))
                or not math.isfinite(float(created)) or created < 0):
            raise ValueError("inventory image created must be non-negative")
        if (isinstance(last_used, bool) or not isinstance(last_used, (int, float))
                or not math.isfinite(float(last_used)) or last_used < 0):
            raise ValueError("inventory image last_used must be non-negative")
        cleaned_images.append({
            "name": name,
            "id": image_id,
            "size_mb": int(size),
            "created": int(created),
            "last_used": int(last_used),
            "derived": bool(item.get("derived", name.startswith("dispatch-deps:"))),
        })
    cleaned["images"] = cleaned_images
    return cleaned


def _clean_service_states(body):
    """Validate the host-authenticated sidecar state report."""
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    raw = body.get("services")
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("services must be a list of at most 8 state objects")
    cleaned = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("services[%d] must be an object" % index)
        unknown = set(item) - {"name", "state", "detail"}
        if unknown:
            raise ValueError("services[%d] has unknown key(s): %s"
                             % (index, ", ".join(sorted(str(key) for key in unknown))))
        name = item.get("name")
        if not isinstance(name, str) or not SERVICE_NAME_RE.fullmatch(name):
            raise ValueError("services[%d].name must be a DNS-safe alias" % index)
        state = item.get("state")
        if not isinstance(state, str) or state not in SERVICE_STATE_NAMES:
            raise ValueError("services[%d].state is invalid" % index)
        entry = {"name": name, "state": state}
        if "detail" in item:
            detail = item["detail"]
            if not isinstance(detail, str) or len(detail) > MAX_SERVICE_DETAIL:
                raise ValueError("services[%d].detail must be a string of at most %d characters"
                                 % (index, MAX_SERVICE_DETAIL))
            entry["detail"] = detail
        cleaned.append(entry)
    return cleaned


def _last_used_by_host(jobs):
    """Latest assignment activity per worker, for fair round-robin tie-breaks."""
    last_used = {}
    for job in jobs:
        host = job.get("host")
        if not host:
            continue
        stamp = max(float(job.get("updated") or 0), float(job.get("created") or 0))
        if stamp > last_used.get(host, 0):
            last_used[host] = stamp
    return last_used


def _metric_label(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _result_fields(body):
    """Validate local-result/finish bodies; return ((exit, duration, logs), error)."""
    if not isinstance(body, dict):
        return None, {"error": "body must be a JSON object"}
    raw_exit = body.get("exit", 1)
    if isinstance(raw_exit, bool):
        return None, {"error": "exit must be an integer"}
    try:
        exit_code = int(raw_exit)
    except (TypeError, ValueError):
        return None, {"error": "exit must be an integer"}
    duration = body.get("duration")
    if duration is not None:
        if isinstance(duration, bool):
            return None, {"error": "duration must be a non-negative number"}
        try:
            duration = float(duration)
        except (TypeError, ValueError):
            return None, {"error": "duration must be a non-negative number"}
        if not math.isfinite(duration) or duration < 0:
            return None, {"error": "duration must be a non-negative number"}
    logs = body.get("logs")
    if logs is not None and not isinstance(logs, str):
        return None, {"error": "logs must be a string"}
    return (exit_code, duration, logs), None


def _job_elapsed(job, now):
    """Elapsed seconds: live for active jobs, run duration for finished jobs."""
    if job["state"] in TERMINAL:
        if job["duration"] is not None:
            return max(0.0, float(job["duration"]))
        return max(0.0, float(job["updated"]) - float(job["created"]))
    return max(0.0, now - float(job["created"]))


def _json_load(value, default):
    try:
        return json.loads(value or default)
    except (TypeError, ValueError):
        return json.loads(default)


def _host_running(host):
    """Return the last heartbeat's job ids, ignoring malformed legacy data."""
    raw = _json_load(host.get("running"), "[]")
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        return set()
    return set(raw)


def _merge_service_states(raw, incoming):
    """Merge reports without allowing non-terminal reports to revive a failure."""
    existing = _json_load(raw, "[]")
    if not isinstance(existing, list):
        existing = []
    merged = [dict(entry) if isinstance(entry, dict) else entry for entry in existing]
    positions = {
        entry.get("name"): index for index, entry in enumerate(merged)
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    }
    for entry in incoming:
        index = positions.get(entry["name"])
        if index is None:
            positions[entry["name"]] = len(merged)
            merged.append(dict(entry))
            continue
        previous = merged[index]
        if (previous.get("state") in ("unhealthy", "failed")
                and entry["state"] in ("ready", "starting", "stopped")):
            continue
        merged[index] = dict(entry)
    return json.dumps(merged, sort_keys=True)


def _attempt_generation_error(job, generation):
    """Return (HTTP status, message) for a stale or missing attempt generation."""
    current = int(job.get("generation") or 1)
    if generation is None:
        if current != 1:
            return 409, "generation is required for retry attempts"
        return None, None
    if isinstance(generation, bool):
        return 400, "generation must be an integer"
    if isinstance(generation, float) and not math.isfinite(generation):
        return 400, "generation must be an integer"
    try:
        requested = int(generation)
    except (TypeError, ValueError, OverflowError):
        return 400, "generation must be an integer"
    if isinstance(generation, float) and not generation.is_integer():
        return 400, "generation must be an integer"
    if requested < 1 or requested > 2**63 - 1:
        return 400, "generation must be an integer"
    if requested != current:
        return 409, "stale attempt generation"
    return None, None


class ArtifactCleanupError(RuntimeError):
    """Raised when a retry cannot remove its previous artifact safely."""


class Manager:
    """All business logic; the HTTP handler is a thin shell over it."""

    def __init__(self, store=None, **cfg):
        self.cfg = dict(DEFAULTS)
        self.cfg.update(cfg)
        self._webhook_url = self.cfg.get("webhook_url") or ""
        self.store = store if store is not None else Store(":memory:")
        self._attempt_lock = threading.RLock()
        self._placement_lock = threading.RLock()

    # -- client API ----------------------------------------------------
    def submit(self, spec):
        if not isinstance(spec, dict):
            return None, 400, {"error": "body must be a JSON object"}
        repo = spec.get("repo")
        cmd = spec.get("cmd")
        image = _clean_image(spec.get("image"))
        if not isinstance(repo, str) or not repo.strip() or not image:
            return None, 400, {"error": "repo, cmd and image are required"}
        repo = repo.strip()
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            return None, 400, {"error": "cmd must be a non-empty list of strings"}
        try:
            env = clean_env(spec["env"] if "env" in spec else {})
            services = clean_services(spec["services"] if "services" in spec else [])
            install = clean_install(spec["install"] if "install" in spec else [])
        except ProfileError as exc:
            return None, 400, {"error": str(exc)}
        needs = spec.get("needs") or []
        if not isinstance(needs, list) or not all(isinstance(x, str) for x in needs):
            return None, 400, {"error": "needs must be a list of strings"}
        caches = spec.get("caches") or []
        if not isinstance(caches, list) or not all(
                isinstance(cache, dict) and isinstance(cache.get("path"), str)
                and isinstance(cache.get("key"), str) for cache in caches):
            return None, 400, {"error": "caches must be a list of {path, key} objects"}
        where = spec.get("where") or "auto"
        if where not in ("auto", "local", "remote"):
            return None, 400, {"error": "where must be auto, local or remote"}
        if where == "local" and services:
            return None, 400, {"error": "services require a Docker worker"}
        if where == "local" and install:
            return None, 400, {"error": "install requires a Docker worker"}
        requested_host = spec.get("host") or ""
        if not isinstance(requested_host, str):
            return None, 400, {"error": "host must be a string"}
        timeout_s = spec.get("timeout_s", 600)
        if timeout_s is None:
            timeout_s = 600
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(float(timeout_s)) or int(timeout_s) < 1):
            return None, 400, {"error": "timeout_s must be a positive integer"}
        timeout_s = int(timeout_s)
        artifacts = spec.get("artifacts") or []
        if not isinstance(artifacts, list) or not all(
                isinstance(path, str) and path and not os.path.isabs(path)
                and ".." not in path.split("/") for path in artifacts):
            return None, 400, {"error": "artifacts must be relative glob patterns"}
        cpus = spec.get("cpus")
        if cpus is not None:
            if isinstance(cpus, bool):
                return None, 400, {"error": "cpus must be a positive number"}
            try:
                cpus = float(cpus)
            except (TypeError, ValueError):
                return None, 400, {"error": "cpus must be a positive number"}
            if not math.isfinite(cpus) or cpus <= 0:
                return None, 400, {"error": "cpus must be a positive number"}
        memory_mb = spec.get("memory_mb")
        if memory_mb is not None:
            if isinstance(memory_mb, bool):
                return None, 400, {"error": "memory_mb must be a positive integer"}
            try:
                memory_mb = int(memory_mb)
            except (TypeError, ValueError):
                return None, 400, {"error": "memory_mb must be a positive integer"}
            if memory_mb <= 0:
                return None, 400, {"error": "memory_mb must be a positive integer"}
        if services and memory_mb is not None and memory_mb < 8 * (1 + len(services)):
            return None, 400, {
                "error": "memory_mb must be at least 8 MiB per container with services"}
        idem = spec.get("idempotency_key") or ""
        if idem and (not isinstance(idem, str) or len(idem.strip()) > 200):
            return None, 400, {"error": "idempotency_key must be at most 200 characters"}
        idem = idem.strip()
        client_platform = spec.get("client_platform") or ""
        if not isinstance(client_platform, str):
            return None, 400, {"error": "client_platform must be a string"}
        client_platform = client_platform.strip().lower()
        if len(client_platform) > 32:
            return None, 400, {"error": "client_platform must be at most 32 characters"}
        repo_path = spec.get("repo_path") or ""
        if not isinstance(repo_path, str) or len(repo_path) > 4096:
            return None, 400, {"error": "repo_path must be a string of at most 4096 characters"}
        repo_path = repo_path.strip()
        now = time.time()
        job_id = "bld-" + secrets.token_hex(8)
        cmd_json = json.dumps(cmd)
        needs_json = json.dumps(sorted(needs))
        env_json = json.dumps(env, sort_keys=True)
        services_json = json.dumps(services, sort_keys=True)
        install_json = json.dumps(install)
        caches_json = json.dumps(caches, sort_keys=True)
        if idem:
            existing = self.store.find_idempotent(idem)
            if existing:
                return existing, 202, None
        tree_id = spec.get("tree_id", "")
        cached = (None if artifacts or not tree_id else self.store.find_cache(
            tree_id, cmd_json, image, needs_json, now,
            self.cfg["cache_ttl"], repo, env_json, services_json,
            caches_json, cpus, memory_mb, install_json))
        base = {
            "id": job_id, "repo": repo, "repo_path": repo_path,
            "cmd": cmd_json, "image": image,
            "needs": needs_json,
            "env": env_json, "services": services_json, "install": install_json,
            "requested": where,
            "requested_host": requested_host,
            "tree_id": spec.get("tree_id") or "",
            "caches": caches_json,
            "artifact_patterns": json.dumps(artifacts),
            "idempotency_key": idem,
            "cpus": cpus, "memory_mb": memory_mb,
            "timeout_s": timeout_s,
            "client_platform": client_platform,
            "created": now, "updated": now,
        }
        if cached:
            base.update({"state": "done", "exit_code": 0, "duration": cached["duration"],
                         "cache_hit": 1, "logs": cached["logs"] or "",
                         "started_at": now, "finished_at": now})
            return self._create_job(base), 202, None
        with self._placement_lock:
            hosts = self.store.list_hosts()
            jobs = self.store.list_jobs()
            running = {h["name"]: self.store.running_count(h["name"]) for h in hosts}
            busy = {h["name"]: scheduler.repo_busy(jobs, h["name"]) for h in hosts}
            last_used = _last_used_by_host(jobs)
            placement = scheduler.decide(
                {"needs": needs, "where": where, "repo": repo, "host": requested_host,
                 "services": bool(services), "install": bool(install), "generation": 1},
                hosts, running, now, self.cfg["staleness"], self.cfg["workspace_root"],
                job_id, busy, last_used)
            host_by_name = {host["name"]: host for host in hosts}
            if placement["where"] == "local":
                base.update({"state": "local", "started_at": now})
            elif placement["where"] == "remote":
                placed = host_by_name[placement["host"]]
                base.update({"state": "pending_sync", "host": placement["host"],
                             "ssh_host": placed.get("ssh_host") or placement["host"],
                             "workspace": placement["workspace"]})
            else:
                base.update({"state": "queued"})
            return self._create_job(base), 202, None

    def _create_job(self, base):
        key = base.get("idempotency_key") or ""
        try:
            return self.store.create_job(base)
        except sqlite3.IntegrityError:
            if key:
                existing = self.store.find_idempotent(key)
                if existing:
                    return existing
            raise

    def get_job(self, job_id):
        job = self.store.get_job(job_id)
        return (job, 200, None) if job else (None, 404, {"error": "unknown job"})

    def jobs_page(self, sort="created", order="asc", limit=None, repo=None, repo_path=None,
                  state=None, host=None, since=None):
        if sort not in SORT_FIELDS:
            raise ValueError("sort must be one of: %s" % ", ".join(SORT_FIELDS))
        if order not in SORT_ORDERS:
            raise ValueError("order must be one of: %s" % ", ".join(SORT_ORDERS))
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)
                                  or limit < 1 or limit > 1000):
            raise ValueError("limit must be an integer between 1 and 1000")
        if since is not None and (isinstance(since, bool) or not isinstance(since, (int, float))):
            raise ValueError("since must be a number")
        now = time.time()
        if sort == "elapsed":
            meta = self.store.query_jobs_meta(
                repo=repo, repo_path=repo_path, state=state, host=host, since=since)
            meta.sort(key=lambda job: (round(_job_elapsed(job, now), 2),
                                       job["created"], job["id"]),
                      reverse=order == "desc")
            total = len(meta)
            if limit is not None:
                meta = meta[:limit]
            rows = self.store.jobs_with_logs([job["id"] for job in meta])
        else:
            rows = self.store.query_jobs(
                repo=repo, repo_path=repo_path, state=state, host=host, since=since,
                order=order, limit=limit)
            total = self.store.count_jobs(
                repo=repo, repo_path=repo_path, state=state, host=host, since=since)
        return ([self.public(job, now=now, include_logs=False) for job in rows], total)

    def jobs(self, sort="created", order="asc", limit=None, repo=None, repo_path=None,
             state=None, host=None, since=None):
        return self.jobs_page(sort, order, limit, repo, repo_path, state, host, since)[0]

    def ready(self, job_id, body):
        job = self.store.get_job(job_id)
        if not job:
            return None, 404, {"error": "unknown job"}
        if job["state"] != "pending_sync":
            return None, 409, {"error": "job is %s, not pending_sync" % job["state"]}
        if not isinstance(body, dict):
            return None, 400, {"error": "body must be a JSON object"}
        now = time.time()
        fields = {"state": "ready", "updated": now, "synced_at": now}
        if body.get("workspace"):
            host = self.store.get_host(job["host"] or "")
            root = ((host or {}).get("workspace_root") or self.cfg["workspace_root"]).rstrip("/")
            candidate = body["workspace"]
            if not isinstance(candidate, str):
                return None, 400, {"error": "workspace must be a string"}
            if not (candidate == root or candidate.startswith(root + "/")) or ".." in candidate:
                return None, 400, {"error": "workspace must live under %s" % root}
            fields["workspace"] = candidate
        return self.store.update_job(job_id, **fields), 200, None

    def local_result(self, job_id, body):
        if not isinstance(body, dict):
            return None, 400, {"error": "body must be a JSON object"}
        with self._attempt_lock:
            job = self.store.get_job(job_id)
            if not job:
                return None, 404, {"error": "unknown job"}
            code, error = _attempt_generation_error(job, body.get("generation"))
            if error:
                return None, code, {"error": error}
            if job["state"] != "local":
                return None, 409, {"error": "job is %s, not local" % job["state"]}
            parsed, error = _result_fields(body)
            if error:
                return None, 400, error
            exit_code, duration, logs = parsed
            now = time.time()
            expected = {"state": "local", "generation": int(job.get("generation") or 1),
                        "logs": job["logs"]}
            job = self.store.update_job_cas(
                job_id, expected,
                {"state": "done" if exit_code == 0 else "failed",
                 "exit_code": exit_code, "duration": duration,
                 "logs": self._capped(job["logs"], logs), "finished_at": now}, now)
            if job is None:
                return None, 409, {"error": "local attempt state or generation changed"}
            self._notify_terminal(job)
            return job, 200, None

    def cancel(self, job_id):
        job = self.store.get_job(job_id)
        if not job:
            return None, 404, {"error": "unknown job"}
        if job["state"] in TERMINAL:
            return None, 409, {"error": "job already %s" % job["state"]}
        if job["state"] == "local":
            return None, 409, {
                "error": "local job runs on the requester; cancel it there"}
        now = time.time()
        cancel_ack = 0 if job["state"] == "running" else 1
        updated = self.store.update_job(job_id, state="cancelled", lease_until=0,
                                        cancel_ack=cancel_ack, updated=now,
                                        finished_at=now)
        self._notify_terminal(updated)
        return updated, 200, None

    def retry(self, job_id, body=None):
        with self._attempt_lock:
            job = self.store.get_job(job_id)
            if not job:
                return None, 404, {"error": "unknown job"}
            body = {} if body is None else body
            if not isinstance(body, dict):
                return None, 400, {"error": "body must be a JSON object"}
            try:
                add_install = clean_install(body["install"]) if "install" in body else []
            except ProfileError as exc:
                return None, 400, {"error": str(exc)}
            if job["state"] not in TERMINAL:
                return None, 409, {"error": "job is still %s" % job["state"]}
            if add_install and job["requested"] == "local":
                return None, 400, {
                    "error": "install requires a Docker worker; resubmit with where=remote"}
            now = time.time()
            host = self.store.get_host(job.get("host") or "")
            if (host and scheduler.host_fresh(host, now, self.cfg["staleness"])
                    and job_id in _host_running(host)):
                return None, 409, {
                    "error": "worker is still cleaning up the previous job; retry shortly"}
            if job["state"] == "cancelled" and job.get("cancel_ack", 1) != 1:
                return None, 409, {
                    "error": "worker is still stopping the cancelled job; retry shortly"}
            updated = self.store.requeue_job(job_id, job["state"], now)
            if updated is None:
                return None, 409, {"error": "job state changed; refresh and retry"}
            if add_install:
                merged = list(json.loads(job.get("install") or "[]"))
                for command in add_install:
                    if command not in merged:
                        merged.append(command)
                if merged != json.loads(job.get("install") or "[]"):
                    updated = self.store.update_job(job_id, install=json.dumps(merged))
            return updated, 200, None

    def _notify_terminal(self, job):
        if not self._webhook_url or not isinstance(job, dict):
            return
        if job.get("state") not in TERMINAL:
            return
        failure = diagnose_failure(job)
        text = "dispatch %s %s on %s: %s (exit %s)" % (
            job.get("id"), job.get("repo"), job.get("host") or "local",
            job.get("state"), job.get("exit_code"))
        if failure and failure.get("summary"):
            text += " — " + failure["summary"]
        payload = {
            "event": "job_finished",
            "text": text,
            "message": text,
            "job_id": job.get("id"),
            "repo": job.get("repo"),
            "state": job.get("state"),
            "exit_code": job.get("exit_code"),
            "host": job.get("host"),
            "duration": job.get("duration"),
            "failure": failure,
        }
        threading.Thread(target=self._send_webhook, args=(payload,), daemon=True).start()

    def _send_webhook(self, payload):
        request = urllib.request.Request(
            self._webhook_url, data=json.dumps(payload).encode(),
            method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "dispatch/%s" % __version__})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read(1)
        except Exception:
            pass

    def ack_cancel(self, job_id):
        job = self.store.get_job(job_id)
        if not job:
            return None, 404, {"error": "unknown job"}
        if job["state"] != "cancelled":
            return None, 409, {"error": "job is not cancelled"}
        now = time.time()
        updated = self.store.ack_cancel(job_id, now, now - self.cfg["staleness"])
        if updated is not None:
            return updated, 200, None
        current = self.store.get_job(job_id)
        if not current:
            return None, 404, {"error": "unknown job"}
        if current["state"] != "cancelled":
            return None, 409, {"error": "job is not cancelled"}
        if current.get("cancel_ack", 1) == 1:
            return current, 200, None
        host = self.store.get_host(current.get("host") or "")
        if host and scheduler.host_fresh(host, time.time(), self.cfg["staleness"]):
            return None, 409, {
                "error": "worker is still live; refusing admin cancel acknowledgement"}
        return None, 409, {"error": "job state changed; refresh and retry"}

    # -- hosts ---------------------------------------------------------
    def add_host(self, body):
        if not isinstance(body, dict):
            return None, 400, {"error": "body must be a JSON object"}
        name = _clean_host_name(body.get("name"))
        if not name:
            return None, 400, {"error": "name must be 1-64 safe characters"}
        labels = body.get("labels")
        if labels is None:
            labels = ["linux"]
        if not isinstance(labels, list) or not all(
                isinstance(label, str) and label for label in labels):
            return None, 400, {"error": "labels must be a list of non-empty strings"}
        token = secrets.token_urlsafe(16)
        raw_slots = body.get("slots", 1)
        raw_uid = body.get("uid", 1000)
        if isinstance(raw_slots, bool) or isinstance(raw_uid, bool):
            return None, 400, {"error": "slots and uid must be integers"}
        try:
            slots = int(raw_slots)
            uid = int(raw_uid)
        except (TypeError, ValueError):
            return None, 400, {"error": "slots and uid must be integers"}
        if slots < 1 or uid < 0:
            return None, 400, {"error": "slots must be >= 1 and uid >= 0"}
        workspace_root = body.get("workspace_root") or self.cfg["workspace_root"]
        if not isinstance(workspace_root, str):
            return None, 400, {"error": "workspace_root must be a string"}
        ssh_host = body.get("ssh_host") or name
        ssh_host = _clean_ssh_host(ssh_host)
        if ssh_host is None:
            return None, 400, {"error": "ssh_host must be a hostname, IP, or user@host"}
        try:
            host = self.store.add_host(
                name, labels, slots, token, uid, workspace_root, ssh_host)
        except ValueError as exc:
            return None, 409, {"error": str(exc)}
        return {"name": host["name"], "labels": json.loads(host["labels"]),
                "slots": host["slots"], "uid": host["uid"],
                "ssh_host": host["ssh_host"],
                "workspace_root": host["workspace_root"], "backend": host["backend"],
                "protocol": host["protocol"],
                "token": token}, 201, None

    def hosts(self):
        return [self.public_host(h) for h in self.store.list_hosts()]

    def rotate_host(self, name):
        if not self.store.get_host(name):
            return None, 404, {"error": "unknown host"}
        token = secrets.token_urlsafe(16)
        host = self.store.set_host_token(name, token)
        payload = self.public_host(host)
        payload["token"] = token
        return payload, 200, None

    def remove_host(self, name):
        host = self.store.get_host(name)
        if not host:
            return None, 404, {"error": "unknown host"}
        if self.store.running_count(name):
            return None, 409, {"error": "host still has running jobs"}
        for job in self.store.list_jobs():
            if job["host"] == name and job["state"] in ("pending_sync", "ready"):
                self.store.update_job(job["id"], state="queued", host=None,
                                      ssh_host="", workspace=None, synced_at=None,
                                      started_at=None, finished_at=None,
                                      updated=time.time())
        self.store.delete_host(name)
        return {"ok": True, "removed": name}, 200, None

    def set_host_status(self, name, status):
        if not self.store.get_host(name):
            return None, 404, {"error": "unknown host"}
        return self.public_host(self.store.set_host_status(name, status)), 200, None

    def update_host(self, name, body):
        if not self.store.get_host(name):
            return None, 404, {"error": "unknown host"}
        if not isinstance(body, dict):
            return None, 400, {"error": "host settings must be a JSON object"}
        fields = {}
        if "ssh_host" in body:
            value = _clean_ssh_host(body["ssh_host"])
            if value is None:
                return None, 400, {"error": "ssh_host must be a hostname, IP, or user@host"}
            fields["ssh_host"] = value
        if "labels" in body:
            value = body["labels"]
            if not isinstance(value, list) or not all(
                    isinstance(x, str) and x for x in value):
                return None, 400, {"error": "labels must be a list of non-empty strings"}
            fields["labels"] = value
        for key in ("slots", "uid"):
            if key in body:
                if isinstance(body[key], bool):
                    return None, 400, {"error": "%s must be an integer" % key}
                try:
                    fields[key] = int(body[key])
                except (TypeError, ValueError):
                    return None, 400, {"error": "%s must be an integer" % key}
                if fields[key] < 0 or (key == "slots" and fields[key] < 1):
                    return None, 400, {"error": "%s is out of range" % key}
        if "workspace_root" in body:
            value = body["workspace_root"]
            if not isinstance(value, str):
                return None, 400, {"error": "workspace_root must be a string"}
            fields["workspace_root"] = value
        if not fields:
            return None, 400, {"error": "no host settings supplied"}
        try:
            host = self.store.update_host(name, **fields)
        except ValueError as exc:
            return None, 400, {"error": str(exc)}
        return self.public_host(host), 200, None

    def public_host(self, host):
        out = {k: host[k] for k in ("name", "ssh_host", "slots", "uid", "status",
                                    "last_seen", "workspace_root")}
        out["backend"] = host.get("backend", "native")
        out["protocol"] = int(host.get("protocol") or 1)
        if out["status"] == "ready" and not scheduler.host_fresh(
                host, time.time(), self.cfg["staleness"]):
            out["status"] = "stale"
        out["labels"] = json.loads(host["labels"])
        out["scope"] = _host_scope(host.get("ssh_host") or host.get("name") or "")
        out["os"] = _host_os(out["labels"])
        inventory = _json_load(host.get("inventory"), "{}")
        if not isinstance(inventory, dict):
            inventory = {}
        out["agent_version"] = inventory.get("agent_version", "")
        features = inventory.get("features")
        out["features"] = features if isinstance(features, list) else []
        out["disk_free_mb"] = inventory.get("disk_free_mb")
        out["cache_used_mb"] = inventory.get("cache_used_mb")
        images = inventory.get("images")
        out["images"] = images if isinstance(images, list) else []
        return out

    def host_name_for_token(self, token):
        if not token:
            return None
        for host in self.store.list_hosts():
            if secrets.compare_digest(host["token"], token):
                return host["name"]
        return None

    def heartbeat(self, body, host_name):
        host = self.store.get_host(host_name)
        if not host:
            return None, 404, {"error": "unknown host"}
        if not isinstance(body, dict):
            return None, 400, {"error": "body must be a JSON object"}
        running = body.get("running") or []
        if not isinstance(running, list) or not all(isinstance(x, str) for x in running):
            return None, 400, {"error": "running must be a list of job ids"}
        running_set = set(running)
        workspace_root = body.get("workspace_root")
        if workspace_root is not None and not isinstance(workspace_root, str):
            return None, 400, {"error": "workspace_root must be a string"}
        backend = body.get("backend")
        if backend is not None and backend not in ("docker", "native"):
            return None, 400, {"error": "backend must be docker or native"}
        protocol = body["protocol"] if "protocol" in body else 1
        if isinstance(protocol, bool) or not isinstance(protocol, int) or protocol < 1:
            return None, 400, {"error": "protocol must be a positive integer"}
        try:
            inventory = _clean_inventory(body.get("inventory"))
        except ValueError as exc:
            return None, 400, {"error": str(exc)}
        with self._attempt_lock:
            now = time.time()
            self.store.touch_host(host_name, now, workspace_root, backend=backend,
                                  protocol=protocol, running=running,
                                  inventory=inventory)
            host = self.store.get_host(host_name) or host
            cancels = []
            for job_id in running:
                job = self.store.get_job(job_id)
                if not job or job["host"] != host_name:
                    continue
                if job["state"] == "cancelled":
                    if job.get("cancel_ack", 1) != 1:
                        cancels.append(job_id)
                elif job["state"] == "running":
                    self.store.update_job(job_id, lease_until=now + self.cfg["lease_ttl"])
            for job in self.store.list_jobs():
                if (job["host"] == host_name and job["state"] == "cancelled"
                        and job.get("cancel_ack", 1) != 1 and job["id"] not in running_set):
                    self.store.update_job(job["id"], cancel_ack=1)
            self._assign_queued(now)
            try:
                lease = self._lease(host, now)
            except ArtifactCleanupError as exc:
                return None, 409, {"error": str(exc)}
            return {"lease": lease, "cancel": cancels}, 200, None

    def _assign_queued(self, now):
        with self._placement_lock:
            self._assign_queued_locked(now)

    def _assign_queued_locked(self, now):
        hosts = self.store.list_hosts()
        live_hosts = [host for host in hosts
                      if scheduler.host_active(host, now, self.cfg["staleness"])]
        if not live_hosts:
            return
        jobs = self.store.list_jobs()
        queued = [job for job in jobs if job["state"] == "queued"]
        if not queued:
            return
        load = {host["name"]: sum(
            1 for job in jobs if job["host"] == host["name"]
            and job["state"] in ("running", "ready", "pending_sync"))
            for host in hosts}
        busy = {host["name"]: scheduler.repo_busy(jobs, host["name"]) for host in hosts}
        last_used = _last_used_by_host(jobs)
        reported = {host["name"]: _host_running(host) for host in live_hosts}
        stamp = 0
        for job in queued:
            spec = {"needs": json.loads(job["needs"] or "[]"),
                    "where": job["requested"] or "auto", "repo": job["repo"],
                    "host": job["requested_host"] or "",
                    "services": bool(json.loads(job.get("services") or "[]")),
                    "install": bool(json.loads(job.get("install") or "[]")),
                    "generation": int(job.get("generation") or 1)}
            candidates = [host for host in live_hosts
                          if job["id"] not in reported.get(host["name"], ())]
            chosen = scheduler.pick_host(
                candidates, spec, load, now, self.cfg["staleness"], busy,
                last_used=last_used)
            if not chosen:
                continue
            root = (chosen.get("workspace_root") or self.cfg["workspace_root"]).rstrip("/")
            workspace = "%s/%s" % (root, job["id"])
            ssh_host = chosen.get("ssh_host") or chosen["name"]
            if not self.store.assign_queued(job["id"], chosen["name"], workspace, now,
                                            ssh_host):
                continue
            load[chosen["name"]] += 1
            busy[chosen["name"]].add(job["repo"])
            stamp += 1
            last_used[chosen["name"]] = now + stamp * 1e-6

    def _lease(self, host, now):
        if host["status"] != "ready":
            return None
        if self.store.running_count(host["name"]) >= int(host["slots"]):
            return None
        busy = scheduler.repo_busy(self.store.list_jobs(), host["name"])
        reported_running = _host_running(host)
        for job in self.store.list_jobs():
            if job["state"] != "ready" or job["host"] != host["name"]:
                continue
            if job["id"] in reported_running:
                continue
            generation = int(job.get("generation") or 1)
            if generation > 1 and int(host.get("protocol") or 1) < 2:
                continue
            if job["repo"] in busy:
                continue
            if ((json.loads(job.get("services") or "[]")
                 or json.loads(job.get("install") or "[]"))
                    and host.get("backend", "native") != "docker"):
                continue
            with self._attempt_lock:
                host = self.store.get_host(host["name"]) or host
                if (job["id"] in _host_running(host)
                        or (generation > 1 and int(host.get("protocol") or 1) < 2)
                        or not self.store.claim_ready(job["id"], host["name"], now,
                                                      self.cfg["lease_ttl"])):
                    continue
                claimed = self.store.get_job(job["id"])
                if claimed is None:
                    continue
                job = claimed
                if generation > 1:
                    # A retry must not inherit the previous attempt's tarball.
                    cleanup = self._remove_artifact_for_attempt(job)
                    if cleanup is None:
                        continue
                    if not cleanup:
                        expected = {"state": "running", "host": host["name"],
                                    "generation": generation}
                        self.store.update_job_cas(
                            job["id"], expected,
                            {"state": "ready", "lease_until": 0,
                             "error": "stale artifact cleanup failed"}, now)
                        raise ArtifactCleanupError(
                            "could not remove stale artifact for job %s" % job["id"])
            return {"job": job["id"], "cmd": json.loads(job["cmd"]),
                    "image": job["image"], "workspace": job["workspace"],
                    "timeout_s": job["timeout_s"],
                    "env": json.loads(job.get("env") or "{}"),
                    "services": json.loads(job.get("services") or "[]"),
                    "install": json.loads(job.get("install") or "[]"),
                    "caches": json.loads(job["caches"] or "[]"),
                    "artifact_patterns": json.loads(job["artifact_patterns"] or "[]"),
                    "cpus": job.get("cpus"), "memory_mb": job.get("memory_mb"),
                    "uid": host["uid"], "generation": job.get("generation", 1)}
        return None

    def _capped(self, existing, extra):
        logs = (existing or "") + (extra or "")
        cap = int(self.cfg["max_log_bytes"])
        if len(logs) > cap:
            marker = "... [log truncated at %d bytes; keeping tail]\n" % cap
            logs = marker + logs[-cap:] if cap else marker
        return logs

    def append_log(self, job_id, chunk, host_name, generation=None):
        with self._attempt_lock:
            job = self.store.get_job(job_id)
            if not job or job["host"] != host_name:
                return None, 404, {"error": "unknown job for host"}
            code, error = _attempt_generation_error(job, generation)
            if error:
                return None, code, {"error": error}
            if not isinstance(chunk, str):
                return None, 400, {"error": "chunk must be a string"}
            if job["state"] != "running":
                return {"ok": True, "ignored": job["state"]}, 200, None
            expected = {"state": "running", "host": host_name,
                        "generation": int(job.get("generation") or 1),
                        "logs": job["logs"]}
            updated = self.store.update_job_cas(
                job_id, expected, {"logs": self._capped(job["logs"], chunk)}, time.time())
            if updated is None:
                return None, 409, {"error": "attempt state or generation changed"}
            return {"ok": True}, 200, None

    def record_service_state(self, job_id, body, host_name, generation=None):
        with self._attempt_lock:
            job = self.store.get_job(job_id)
            if not job or job["host"] != host_name:
                return None, 404, {"error": "unknown job for host"}
            code, error = _attempt_generation_error(job, generation)
            if error:
                return None, code, {"error": error}
            try:
                states = _clean_service_states(body)
            except ValueError as exc:
                return None, 400, {"error": str(exc)}
            if job["state"] != "running":
                return {"ok": True, "ignored": job["state"]}, 200, None
            expected = {"state": "running", "host": host_name,
                        "generation": int(job.get("generation") or 1),
                        "services_state": job["services_state"]}
            updated = self.store.update_job_cas(
                job_id, expected,
                {"services_state": _merge_service_states(job["services_state"], states)},
                time.time())
            if updated is None:
                return None, 409, {"error": "attempt state or generation changed"}
            return {"ok": True}, 200, None

    def finish(self, job_id, body, host_name, generation=None):
        with self._attempt_lock:
            job = self.store.get_job(job_id)
            if not job or job["host"] != host_name:
                return None, 404, {"error": "unknown job for host"}
            code, error = _attempt_generation_error(job, generation)
            if error:
                return None, code, {"error": error}
            if job["state"] != "running":
                return {"ok": True, "ignored": job["state"]}, 200, None
            parsed, error = _result_fields(body)
            if error:
                return None, 400, error
            exit_code, duration, logs = parsed
            now = time.time()
            expected = {"state": "running", "host": host_name,
                        "generation": int(job.get("generation") or 1),
                        "logs": job["logs"]}
            updated = self.store.update_job_cas(
                job_id, expected,
                {"state": "done" if exit_code == 0 else "failed", "exit_code": exit_code,
                 "duration": duration, "logs": self._capped(job["logs"], logs),
                 "lease_until": 0, "finished_at": now}, now)
            if updated is None:
                return None, 409, {"error": "attempt state or generation changed"}
            self._notify_terminal(updated)
            return updated, 200, None

    # -- artifacts -----------------------------------------------------
    def _artifact_path(self, job_id):
        if not job_id or os.path.basename(job_id) != job_id:
            return None
        return os.path.join(self.cfg["artifact_root"], job_id + ".tar.gz")

    def _remove_artifact(self, job_id):
        path = self._artifact_path(job_id)
        if not path:
            return False
        try:
            os.remove(path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    def _remove_artifact_for_attempt(self, job):
        """Remove a tarball only while the same attempt still owns the row."""
        with self._attempt_lock:
            current = self.store.get_job(job["id"])
            if current is None:
                return None
            if (current["state"] != job["state"]
                    or int(current.get("generation") or 1)
                    != int(job.get("generation") or 1)):
                return None
            return self._remove_artifact(job["id"])

    def store_artifact(self, job_id, data, host_name, generation=None):
        with self._attempt_lock:
            job = self.store.get_job(job_id)
            if not job or job["host"] != host_name:
                return None, 404, {"error": "unknown job for host"}
            code, error = _attempt_generation_error(job, generation)
            if error:
                return None, code, {"error": error}
            if job["state"] != "running":
                return None, 409, {"error": "job is %s, not running" % job["state"]}
            expected = {"state": "running", "host": host_name,
                        "generation": int(job.get("generation") or 1)}
            return self._store_artifact_data(job_id, data, expected=expected)

    def store_local_artifact(self, job_id, data, generation=None):
        with self._attempt_lock:
            job = self.store.get_job(job_id)
            if not job:
                return None, 404, {"error": "unknown job"}
            code, error = _attempt_generation_error(job, generation)
            if error:
                return None, code, {"error": error}
            if job["state"] != "local":
                return None, 409, {"error": "job is %s, not local" % job["state"]}
            expected = {"state": "local", "generation": int(job.get("generation") or 1)}
            return self._store_artifact_data(job_id, data, expected=expected)

    def _store_artifact_data(self, job_id, data, expected=None):
        if not data:
            return None, 400, {"error": "empty artifact"}
        if len(data) > int(self.cfg["max_artifact_bytes"]):
            return None, 413, {"error": "artifact too large"}
        path = self._artifact_path(job_id)
        if path is None:
            return None, 400, {"error": "invalid job id"}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            files, summary = parse_bundle(data)
            meta = [{"name": os.path.basename(path), "size": len(data),
                     "sha256": hashlib.sha256(data).hexdigest(), "files": files}]
            fields = {"artifacts": json.dumps(meta),
                      "test_summary": json.dumps(summary) if summary else None}
            if expected is None:
                self.store.update_job(job_id, **fields)
            else:
                updated = self.store.update_job_cas(job_id, expected, fields, time.time())
                if updated is None:
                    return None, 409, {"error": "attempt state or generation changed"}
            # Publish the live tarball only after the database CAS succeeds.
            os.replace(tmp, path)
        finally:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass
        return {"artifact": meta[0], "test_summary": summary}, 200, None

    def get_artifact(self, job_id):
        job = self.store.get_job(job_id)
        if not job:
            return None, 404, {"error": "unknown job"}
        try:
            artifacts = json.loads(job["artifacts"] or "[]")
        except ValueError:
            artifacts = []
        if not artifacts:
            return None, 404, {"error": "no artifact"}
        path = self._artifact_path(job_id)
        if not path or not os.path.isfile(path):
            return None, 404, {"error": "artifact file missing"}
        with open(path, "rb") as fh:
            return fh.read(), 200, None

    # -- upkeep / views ------------------------------------------------
    def _requeue_lost_worker(self, job, now):
        hosts = [host for host in self.store.list_hosts() if host["name"] != job["host"]]
        jobs = self.store.list_jobs()
        running = {host["name"]: self.store.running_count(host["name"]) for host in hosts}
        busy = {host["name"]: scheduler.repo_busy(jobs, host["name"]) for host in hosts}
        last_used = _last_used_by_host(jobs)
        services = bool(json.loads(job.get("services") or "[]"))
        install = bool(json.loads(job.get("install") or "[]"))
        needs_docker = services or install
        generation = int(job.get("generation") or 1) + 1
        spec = {"needs": json.loads(job["needs"] or "[]"), "repo": job["repo"],
                "services": services, "install": install, "generation": generation}
        host = scheduler.pick_host(hosts, spec, running, now, self.cfg["staleness"], busy,
                                   last_used=last_used)
        if host:
            root = (host.get("workspace_root") or self.cfg["workspace_root"]).rstrip("/")
            return {"state": "pending_sync", "host": host["name"],
                    "ssh_host": host.get("ssh_host") or host["name"],
                    "workspace": "%s/%s" % (root, job["id"]),
                    "attempts": 1, "lease_until": 0, "synced_at": None,
                    "started_at": None, "finished_at": None,
                    "artifacts": "[]", "test_summary": None,
                    "generation": generation, "services_state": "[]",
                    "error": "worker lost lease; rerouted to %s" % host["name"]}
        if job["requested"] == "remote":
            return {"state": "failed", "attempts": 1, "lease_until": 0,
                    "error": "infra: lost lease; no replacement worker",
                    "finished_at": now}
        if needs_docker:
            # Sidecars and dependency installs must wait for a Docker worker,
            # never run locally.
            return {"state": "queued", "host": None, "workspace": None, "ssh_host": "",
                    "attempts": 1, "lease_until": 0, "synced_at": None,
                    "started_at": None, "finished_at": None,
                    "artifacts": "[]", "test_summary": None,
                    "generation": generation, "services_state": "[]",
                    "error": "worker lost lease; awaiting a Docker worker"}
        return {"state": "local", "host": None, "workspace": None, "ssh_host": "",
                "attempts": 1, "lease_until": 0, "synced_at": None,
                "started_at": now, "finished_at": None,
                "artifacts": "[]", "test_summary": None,
                "generation": generation, "services_state": "[]",
                "error": "worker lost lease; running locally"}

    def reap(self, now=None):
        now = time.time() if now is None else now
        changed = []
        for job in self.store.list_jobs():
            if job["state"] == "running" and float(job["lease_until"] or 0) <= now:
                expiry = scheduler.expiry_update(job, now)
                update = (expiry if expiry and expiry.get("state") == "failed"
                          else self._requeue_lost_worker(job, now))
            elif job["state"] == "local" and (
                    now - float(job["updated"])
                    > 2 * float(job.get("timeout_s") or 600) + float(self.cfg["stale_after"])):
                # Local fallback runs on the requester; a crashed CLI never posts local-result.
                # The runner may wait up to timeout for a local slot, then run for another timeout.
                update = {"state": "failed", "error": "stale: local runner result missing"}
            else:
                update = scheduler.stale_update(job, now, float(self.cfg["stale_after"]))
            if update:
                if update.get("state") in TERMINAL:
                    update.setdefault("finished_at", now)
                expected = {"state": job["state"],
                            "generation": int(job.get("generation") or 1)}
                if job["state"] == "running":
                    expected["lease_until"] = job["lease_until"]
                with self._attempt_lock:
                    result = self.store.update_job_cas(job["id"], expected, update, now)
                if result:
                    changed.append(result)
                    if result.get("state") in TERMINAL:
                        self._notify_terminal(result)
        cutoff = now - float(self.cfg["job_ttl"])
        with self._attempt_lock:
            for job in self.store.list_jobs():
                if job["state"] not in TERMINAL or float(job["updated"]) >= cutoff:
                    continue
                current = self.store.get_job(job["id"])
                if (current is not None and current["state"] in TERMINAL
                        and current["state"] == job["state"]
                        and int(current.get("generation") or 1)
                        == int(job.get("generation") or 1)
                        and current.get("updated") == job.get("updated")):
                    self._remove_artifact(job["id"])
            self.store.purge_terminal(cutoff)
        return changed

    def status(self):
        by_state = self.store.job_state_counts()
        return {"version": __version__, "jobs": sum(by_state.values()), "by_state": by_state,
                "hosts": self.hosts()}

    def metrics(self):
        jobs = self.store.list_jobs()
        lines = ["# HELP dispatch_jobs jobs by state", "# TYPE dispatch_jobs gauge"]
        counts = {}
        for job in jobs:
            counts[job["state"]] = counts.get(job["state"], 0) + 1
        for state in sorted(counts):
            lines.append('dispatch_jobs{state="%s"} %d'
                         % (_metric_label(state), counts[state]))
        lines += ["# HELP dispatch_hosts hosts by status", "# TYPE dispatch_hosts gauge"]
        for host in self.store.list_hosts():
            lines.append('dispatch_hosts{host="%s",status="%s"} 1'
                         % (_metric_label(host["name"]), _metric_label(host["status"])))
        cache_hits = sum(1 for job in jobs if job["cache_hit"])
        lines += ["# HELP dispatch_cache_hits_total cached jobs in the retained window",
                  "# TYPE dispatch_cache_hits_total gauge",
                  "dispatch_cache_hits_total %d" % cache_hits]
        service_jobs = sum(1 for job in jobs if _json_load(job.get("services"), "[]"))
        lines += ["# HELP dispatch_jobs_with_services jobs with sidecar services",
                  "# TYPE dispatch_jobs_with_services gauge",
                  "dispatch_jobs_with_services %d" % service_jobs]
        now = time.time()
        wait_values = []
        for job in jobs:
            if job.get("started_at") is not None:
                wait_values.append(max(0.0, float(job["started_at"]) - float(job["created"])))
            elif job["state"] not in TERMINAL:
                wait_values.append(max(0.0, now - float(job["created"])))
        run_values = [max(0.0, float(job["duration"])) for job in jobs
                      if job["duration"] is not None]
        artifact_bytes = sum(
            int(item.get("size") or 0)
            for job in jobs for item in json.loads(job["artifacts"] or "[]"))
        lines += ["# HELP dispatch_job_wait_seconds_sum seconds waiting in the retained window",
                  "# TYPE dispatch_job_wait_seconds_sum gauge",
                  "dispatch_job_wait_seconds_sum %.2f" % sum(wait_values),
                  "dispatch_job_wait_seconds_count %d" % len(wait_values),
                  "# HELP dispatch_job_run_seconds_sum run seconds in the retained window",
                  "# TYPE dispatch_job_run_seconds_sum gauge",
                  "dispatch_job_run_seconds_sum %.2f" % sum(run_values),
                  "dispatch_job_run_seconds_count %d" % len(run_values),
                  "# HELP dispatch_artifact_bytes_total stored artifact bytes",
                  "# TYPE dispatch_artifact_bytes_total gauge",
                  "dispatch_artifact_bytes_total %d" % artifact_bytes]
        return "\n".join(lines) + "\n"

    def public(self, job, now=None, include_logs=True):
        now = time.time() if now is None else now
        out = {k: job[k] for k in ("id", "repo", "repo_path", "requested", "image", "state",
                                   "host", "workspace",
                                   "ssh_host", "exit_code", "duration", "attempts", "cache_hit",
                                   "client_platform",
                                   "created", "updated")}
        out["generation"] = int(job.get("generation") or 1)
        out["cache_hit"] = bool(job["cache_hit"])
        out["cmd"] = json.loads(job["cmd"])
        out["needs"] = json.loads(job["needs"] or "[]")
        out["caches"] = json.loads(job["caches"] or "[]")
        raw_install = _json_load(job.get("install"), "[]")
        out["install"] = raw_install if isinstance(raw_install, list) else []
        env = _json_load(job.get("env"), "{}")
        if not isinstance(env, dict):
            env = {}
        out["env_keys"] = sorted(env)
        raw_services = _json_load(job.get("services"), "[]")
        if not isinstance(raw_services, list):
            raw_services = []
        out["services"] = []
        for service in raw_services:
            if not isinstance(service, dict):
                continue
            service_env = service.get("env") or {}
            if not isinstance(service_env, dict):
                service_env = {}
            out["services"].append({
                "name": service.get("name"), "image": service.get("image"),
                "env_keys": sorted(service_env)})
        service_status = _json_load(job.get("services_state"), "[]")
        out["service_status"] = []
        if isinstance(service_status, list):
            for entry in service_status:
                if not isinstance(entry, dict):
                    continue
                if (isinstance(entry.get("name"), str)
                        and isinstance(entry.get("state"), str)
                        and entry.get("state") in SERVICE_STATE_NAMES):
                    out["service_status"].append(
                        {"name": entry["name"], "state": entry["state"]})
        if include_logs:
            out["logs"] = job["logs"] or ""
        out["error"] = job["error"]
        diagnosis = diagnose_failure(job)
        if diagnosis:
            out["failure"] = diagnosis
        if job["state"] == "queued":
            reason = self._queue_reason(job)
            if reason:
                out["queue_reason"] = reason
        out["elapsed"] = round(_job_elapsed(job, now), 2)
        out["artifacts"] = json.loads(job["artifacts"] or "[]")
        out["test_summary"] = (json.loads(job["test_summary"])
                               if job["test_summary"] else None)
        started = job.get("started_at")
        finished = job.get("finished_at")
        if job["state"] in TERMINAL and finished is None:
            finished = job["updated"]
        wait_until = started if started is not None else (
            finished if finished is not None else now)
        out["timings"] = {
            "synced_at": job.get("synced_at"),
            "started_at": started,
            "finished_at": finished,
            "wait_seconds": round(max(0.0, float(wait_until) - float(job["created"])), 2),
            "run_seconds": (round(max(0.0, float(job["duration"])), 2)
                            if job["duration"] is not None else None),
        }
        return out

    def _queue_reason(self, job):
        now = time.time()
        hosts = [host for host in self.store.list_hosts()
                 if scheduler.host_active(host, now, self.cfg["staleness"])]
        requested = job.get("requested_host") or ""
        if requested:
            pool = [host for host in hosts if host["name"] == requested]
            if not pool:
                raw = self.store.get_host(requested)
                if raw and raw.get("status") == "draining":
                    return "requested worker %s is draining" % requested
                return "requested worker %s is offline or stale" % requested
        else:
            pool = hosts
        install = bool(_json_load(job.get("install"), "[]"))
        services = bool(_json_load(job.get("services"), "[]"))
        spec = {
            "needs": sorted(_json_load(job.get("needs"), "[]") or []),
            "repo": job.get("repo") or "",
            "services": services,
            "install": install,
            "generation": int(job.get("generation") or 1),
        }
        eligible = [
            host for host in pool
            if scheduler.host_eligible(
                host, spec, self.store.running_count(host["name"]), now,
                self.cfg["staleness"])]
        if not eligible:
            if install and not any("install" in scheduler.host_features(host)
                                   for host in pool):
                return "waiting for a Docker worker with install support"
            if install or services:
                return "waiting for an eligible Docker worker"
            return "no eligible worker is ready"
        jobs = self.store.list_jobs()
        repo = job.get("repo") or ""
        busy_by_host = {host["name"]: scheduler.repo_busy(jobs, host["name"])
                        for host in eligible}
        if all(repo in busy_by_host[host["name"]] for host in eligible):
            return "waiting for the repository lock on " + ", ".join(
                sorted(host["name"] for host in eligible))
        return "waiting for a free worker slot"


class PayloadTooLarge(Exception):
    """Raised when a request body exceeds the configured limit."""


def _dashboard_html():
    path = os.path.join(os.path.dirname(__file__), "web", "index.html")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    manager = None  # injected by make_server

    def log_message(self, *args):
        pass

    def _send(self, code, payload, content_type="application/json"):
        body = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_raw(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > int(self.manager.cfg["max_body_bytes"]):
            raise PayloadTooLarge("body larger than %d bytes"
                                  % int(self.manager.cfg["max_body_bytes"]))
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("body must be a JSON object")
        return parsed

    def _client_ok(self):
        token = self.manager.cfg.get("token") or ""
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        return secrets.compare_digest(header, "Bearer " + token)

    def _host_ok(self):
        token = self.headers.get("X-Dispatch-Host-Token", "")
        return self.manager.host_name_for_token(token)

    def do_GET(self):
        path = urlsplit(self.path).path.rstrip("/") or "/"
        mgr = self.manager
        if path == "/":
            return self._send(200, _dashboard_html(), "text/html; charset=utf-8")
        if path == "/favicon.svg":
            path = os.path.join(os.path.dirname(__file__), "web", "favicon.svg")
            with open(path, "rb") as fh:
                return self._send_raw(200, fh.read(), "image/svg+xml")
        if path == "/healthz":
            return self._send(200, {"ok": True, "version": __version__})
        if not self._client_ok():
            return self._send(401, {"error": "unauthorized"})
        if path == "/v1/status":
            return self._send(200, mgr.status())
        if path == "/v1/metrics":
            return self._send(200, mgr.metrics(), "text/plain; charset=utf-8")
        if path == "/v1/hosts":
            return self._send(200, {"hosts": mgr.hosts()})
        if path == "/v1/jobs":
            query = parse_qs(urlsplit(self.path).query)
            try:
                limit = query.get("limit", [None])[0]
                limit = int(limit) if limit not in (None, "") else None
                if limit is not None and (limit < 1 or limit > 1000):
                    raise ValueError("limit must be an integer between 1 and 1000")
                since = query.get("since", [None])[0]
                since = float(since) if since not in (None, "") else None
                jobs, total = mgr.jobs_page(
                    sort=query.get("sort", ["created"])[0],
                    order=query.get("order", ["asc"])[0],
                    limit=limit,
                    repo=query.get("repo", [""])[0],
                    repo_path=query.get("repo_path", [""])[0],
                    state=query.get("state", [""])[0],
                    host=query.get("host", [""])[0],
                    since=since,
                )
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            return self._send(200, {"jobs": jobs, "total_matching": total})
        if path.startswith("/v1/jobs/") and path.endswith("/artifact"):
            job_id = path.split("/")[3]
            data, code, err = mgr.get_artifact(job_id)
            if err:
                return self._send(code, err)
            return self._send_raw(code, data, "application/gzip")
        if path.startswith("/v1/jobs/"):
            job_id = path.split("/")[3]
            job, code, err = mgr.get_job(job_id)
            if err:
                return self._send(code, err)
            return self._send(200, mgr.public(job))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlsplit(self.path).path.rstrip("/") or "/"
        mgr = self.manager
        if path.startswith("/v1/attempts/") and path.endswith("/artifact"):
            return self._artifact_upload(path)
        if path.startswith("/v1/jobs/") and path.endswith("/local-artifact"):
            return self._local_artifact_upload(path)
        try:
            body = self._body()
        except PayloadTooLarge as exc:
            return self._send(413, {"error": str(exc)})
        except ValueError as exc:
            return self._send(400, {"error": "bad json: %s" % exc})
        if path == "/v1/jobs":
            if not self._client_ok():
                return self._send(401, {"error": "unauthorized"})
            job, code, err = mgr.submit(body)
            return self._send(code, err if err else mgr.public(job))
        if path == "/v1/hosts":
            if not self._client_ok():
                return self._send(401, {"error": "unauthorized"})
            payload, code, err = mgr.add_host(body)
            return self._send(code, err if err else payload)
        host_parts = path.split("/")
        if len(host_parts) == 5 and host_parts[1:3] == ["v1", "hosts"]:
            host_name = host_parts[3]
            action = host_parts[4]
            if action == "heartbeat":
                return self._heartbeat(body, host_name)
            if action == "rotate":
                if not self._client_ok():
                    return self._send(401, {"error": "unauthorized"})
                payload, code, err = mgr.rotate_host(host_name)
                return self._send(code, err if err else payload)
            if action in ("drain", "undrain"):
                if not self._client_ok():
                    return self._send(401, {"error": "unauthorized"})
                status = "draining" if action == "drain" else "ready"
                payload, code, err = mgr.set_host_status(host_name, status)
                return self._send(code, err if err else payload)
        if path.startswith("/v1/jobs/") and path.endswith("/ready"):
            if not self._client_ok():
                return self._send(401, {"error": "unauthorized"})
            job, code, err = mgr.ready(path.split("/")[3], body)
            return self._send(code, err if err else mgr.public(job))
        if path.startswith("/v1/jobs/") and path.endswith("/local-result"):
            if not self._client_ok():
                return self._send(401, {"error": "unauthorized"})
            job, code, err = mgr.local_result(path.split("/")[3], body)
            return self._send(code, err if err else mgr.public(job))
        if path.startswith("/v1/jobs/") and path.endswith("/retry"):
            if not self._client_ok():
                return self._send(401, {"error": "unauthorized"})
            job, code, err = mgr.retry(path.split("/")[3], body)
            return self._send(code, err if err else mgr.public(job))
        if path.startswith("/v1/jobs/") and path.endswith("/ack-cancel"):
            if not self._client_ok():
                return self._send(401, {"error": "unauthorized"})
            job, code, err = mgr.ack_cancel(path.split("/")[3])
            return self._send(code, err if err else mgr.public(job))
        if path.startswith("/v1/attempts/") and path.endswith("/log"):
            return self._attempt(path.split("/")[3], body, log=True)
        if path.startswith("/v1/attempts/") and path.endswith("/finish"):
            return self._attempt(path.split("/")[3], body, log=False)
        if path.startswith("/v1/attempts/") and path.endswith("/services"):
            return self._services(path.split("/")[3], body)
        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        path = urlsplit(self.path).path.rstrip("/")
        if not self._client_ok():
            return self._send(401, {"error": "unauthorized"})
        if path.startswith("/v1/hosts/"):
            payload, code, err = self.manager.remove_host(path.split("/")[3])
            return self._send(code, err if err else payload)
        if path.startswith("/v1/jobs/"):
            job, code, err = self.manager.cancel(path.split("/")[3])
            return self._send(code, err if err else self.manager.public(job))
        return self._send(404, {"error": "not found"})

    def do_PATCH(self):
        path = urlsplit(self.path).path.rstrip("/")
        if not self._client_ok():
            return self._send(401, {"error": "unauthorized"})
        try:
            body = self._body()
        except PayloadTooLarge as exc:
            return self._send(413, {"error": str(exc)})
        except ValueError as exc:
            return self._send(400, {"error": "bad json: %s" % exc})
        if path.startswith("/v1/hosts/"):
            payload, code, err = self.manager.update_host(path.split("/")[3], body)
            return self._send(code, err if err else payload)
        return self._send(404, {"error": "not found"})

    def _heartbeat(self, body, name):
        host_name = self._host_ok()
        if not host_name:
            return self._send(401, {"error": "host token required"})
        if host_name != name:
            return self._send(404, {"error": "unknown host"})
        payload, code, err = self.manager.heartbeat(body, host_name)
        return self._send(code, err if err else payload)

    def _attempt(self, job_id, body, log):
        host_name = self._host_ok()
        if not host_name:
            return self._send(401, {"error": "host token required"})
        generation = body.get("generation")
        if generation is None:
            generation = self.headers.get("X-Dispatch-Generation")
        if log:
            payload, code, err = self.manager.append_log(
                job_id, body.get("chunk", ""), host_name, generation=generation)
        else:
            payload, code, err = self.manager.finish(
                job_id, body, host_name, generation=generation)
        return self._send(code, err if err else payload)

    def _services(self, job_id, body):
        host_name = self._host_ok()
        if not host_name:
            return self._send(401, {"error": "host token required"})
        generation = body.get("generation")
        if generation is None:
            generation = self.headers.get("X-Dispatch-Generation")
        payload, code, err = self.manager.record_service_state(
            job_id, body, host_name, generation=generation)
        return self._send(code, err if err else payload)

    def _artifact_upload(self, path):
        host_name = self._host_ok()
        if not host_name:
            return self._send(401, {"error": "host token required"})
        job_id = path.split("/")[3]
        length = int(self.headers.get("Content-Length") or 0)
        limit = int(self.manager.cfg["max_artifact_bytes"])
        if length > limit:
            return self._send(413, {"error": "artifact too large"})
        if length <= 0:
            return self._send(400, {"error": "empty artifact"})
        raw = self.rfile.read(length)
        generation = parse_qs(urlsplit(self.path).query).get("generation", [None])[0]
        if generation is None:
            generation = self.headers.get("X-Dispatch-Generation")
        payload, code, err = self.manager.store_artifact(
            job_id, raw, host_name, generation=generation)
        return self._send(code, err if err else payload)

    def _local_artifact_upload(self, path):
        if not self._client_ok():
            return self._send(401, {"error": "unauthorized"})
        job_id = path.split("/")[3]
        length = int(self.headers.get("Content-Length") or 0)
        limit = int(self.manager.cfg["max_artifact_bytes"]) * 2 + 4096
        if length > limit:
            return self._send(413, {"error": "artifact too large"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                return self._send(400, {"error": "invalid local artifact payload"})
            data = base64.b64decode(body.get("data") or "", validate=True)
        except (ValueError, TypeError, binascii.Error):
            return self._send(400, {"error": "invalid local artifact payload"})
        payload, code, err = self.manager.store_local_artifact(
            job_id, data, generation=body.get("generation"))
        return self._send(code, err if err else payload)


def make_server(host="127.0.0.1", port=8129, manager=None, **cfg):
    mgr = manager or Manager(**cfg)
    handler = type("BoundHandler", (Handler,), {"manager": mgr})
    server = ThreadingHTTPServer((host, port), handler)
    return server, mgr


def main(argv=None):  # pragma: no cover - entry point
    import argparse
    parser = argparse.ArgumentParser(prog="dispatch-server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8129)
    parser.add_argument("--db", default=":memory:")
    parser.add_argument("--token", default=os.environ.get("DISPATCH_TOKEN", ""))
    parser.add_argument("--lease-ttl", type=float, default=60.0)
    parser.add_argument("--workspace-root", default="/tmp/dispatch/ws")
    parser.add_argument("--webhook-url", default=os.environ.get("DISPATCH_WEBHOOK_URL", ""))
    args = parser.parse_args(argv)
    if not args.token and args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("--token is required when binding to a non-loopback address")
    manager = Manager(Store(args.db), token=args.token, lease_ttl=args.lease_ttl,
                      workspace_root=args.workspace_root, webhook_url=args.webhook_url)
    server, manager = make_server(args.host, args.port, manager=manager)
    threading.Thread(target=_reaper_loop, args=(manager,), daemon=True).start()
    print("dispatch on %s:%d" % (args.host, args.port), flush=True)
    server.serve_forever()


def _reaper_loop(manager, interval=2.0):  # pragma: no cover - background
    while True:
        time.sleep(interval)
        manager.reap()


if __name__ == "__main__":  # pragma: no cover
    main()
