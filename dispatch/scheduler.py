"""Pure placement and lease decisions (no I/O, easy to test)."""
import json


def host_fresh(host, now, staleness):
    seen = float(host["last_seen"] or 0)
    return seen > 0 and now - seen <= staleness


def host_active(host, now, staleness):
    """A worker can take new work only while it is ready and heartbeating."""
    return host["status"] == "ready" and host_fresh(host, now, staleness)


def host_inventory(host):
    """Return the worker-reported inventory dict (never raises)."""
    raw = host.get("inventory")
    if raw is None and isinstance(host.get("features"), list):
        return {"features": host["features"]}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def host_features(host):
    """Return the worker's advertised feature list."""
    features = host_inventory(host).get("features")
    if not isinstance(features, list):
        return []
    return [feature for feature in features if isinstance(feature, str)]


def host_eligible(host, spec, running, now, staleness):
    if not host_active(host, now, staleness):
        return False
    requested = spec.get("host")
    if requested and host["name"] != requested:
        return False
    if (int(spec.get("generation") or 1) > 1
            and int(host.get("protocol") or 1) < 2):
        return False
    if ((spec.get("services") or spec.get("install"))
            and host.get("backend", "native") != "docker"):
        return False
    if spec.get("install") and "install" not in host_features(host):
        return False
    needs = set(spec.get("needs") or [])
    labels = set(json.loads(host["labels"] or "[]"))
    if not needs.issubset(labels):
        return False
    return running < int(host["slots"])


def repo_busy(jobs, host_name):
    """Repositories with a running job on this host (caches are not concurrency-safe)."""
    return {job["repo"] for job in jobs
            if job["state"] == "running" and job.get("host") == host_name}


def pick_host(hosts, spec, running_by_host, now, staleness, busy_repos=None,
              last_used=None):
    busy_repos = busy_repos or {}
    last_used = last_used or {}
    eligible = [
        h for h in hosts
        if host_eligible(h, spec, running_by_host.get(h["name"], 0), now, staleness)
        and spec.get("repo") not in busy_repos.get(h["name"], set())
    ]
    eligible.sort(key=lambda h: (running_by_host.get(h["name"], 0),
                                 last_used.get(h["name"], 0), h["name"]))
    return eligible[0] if eligible else None


def decide(spec, hosts, running_by_host, now, staleness, workspace_root, job_id,
           busy_repos=None, last_used=None):
    """Return {'where': local|remote|queue, ...} for a job that has no cache hit."""
    where = spec.get("where") or "auto"
    needs_docker = bool(spec.get("services") or spec.get("install"))
    if where == "local":
        if needs_docker:
            return {"where": "queue"}
        return {"where": "local"}
    requested = spec.get("host") or ""
    requested_host = next((h for h in hosts if h["name"] == requested), None)
    if requested_host is not None and requested_host["status"] != "ready":
        # An explicitly draining pin still waits for that worker; only a
        # stale/offline pin falls through to live replacements below.
        return {"where": "queue"}
    pinned = requested_host is not None and host_active(requested_host, now, staleness)
    if not pinned:
        spec = {key: value for key, value in spec.items() if key != "host"}
    host = pick_host(hosts, spec, running_by_host, now, staleness, busy_repos,
                     last_used=last_used)
    if host is None:
        if needs_docker:
            # Sidecars and dependency installs require Docker; never silently run
            # them on a native worker or on the requester's local fallback.
            return {"where": "queue"}
        if pinned:
            # A live pinned worker that is busy/full/incompatible keeps the
            # job queued; the user explicitly asked for that worker.
            return {"where": "queue"}
        if where == "remote":
            return {"where": "queue"}
        # Auto jobs always have a home: if no live worker can take the job now
        # (all down, busy, full, draining or label-incompatible), run locally.
        return {"where": "local"}
    root = (host.get("workspace_root") or workspace_root).rstrip("/")
    return {"where": "remote", "host": host["name"],
            "workspace": "%s/%s" % (root, job_id)}


def stale_update(job, now, stale_after):
    """Pre-execution states must make progress; otherwise fail them (client/host gone)."""
    if job["state"] not in ("queued", "pending_sync", "ready"):
        return None
    if now - float(job["updated"]) <= stale_after:
        return None
    return {"state": "failed", "error": "stale: no progress for %ss" % int(stale_after)}


def expiry_update(job, now):
    """Return the store update for an expired lease, or None when the lease is live."""
    if job["state"] != "running" or float(job["lease_until"] or 0) > now:
        return None
    attempts = int(job["attempts"] or 0) + 1
    if attempts > 1:
        return {"state": "failed", "attempts": attempts, "lease_until": 0,
                "error": "infra: lost lease twice"}
    return {"state": "ready", "attempts": attempts, "lease_until": 0}
