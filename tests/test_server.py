import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest

from dispatch import server as server_mod
from dispatch.server import Manager, make_server
from dispatch.store import Store

SPEC = {"repo": "my-app", "cmd": ["pytest", "-q"], "image": "python:3.14-slim",
        "needs": ["linux"], "tree_id": "abc123"}


def hdr(token):
    return {"X-Dispatch-Host-Token": token}


def running_job(http_call, host, spec=None):
    _, job = http_call("POST", "/v1/jobs", spec or SPEC)
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    _, body = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert body["lease"]["job"] == job["id"]
    return job


def test_health_dashboard_and_unknown_path(http_call):
    code, body = http_call("GET", "/healthz")
    assert code == 200 and body["ok"] is True
    code, html = http_call("GET", "/")
    assert code == 200 and "<title>dispatch</title>" in html
    assert 'class="brand"' in html and "<h1>dispatch</h1>" in html
    assert "agentic task runner manager" not in html
    assert http_call("GET", "/nope")[0] == 404


def test_dashboard_progress_elapsed_and_sort_controls(http_call):
    code, html = http_call("GET", "/")
    assert code == 200
    for needle in (
        'id="th-created"', 'id="th-elapsed"', 'aria-sort',
        "setSort('created')", "setSort('elapsed')", "progressHtml",
        "fmtElapsed", "fmtTime", 'role="progressbar"',
        "/v1/jobs?sort=${sortKey}&order=${sortDir}&limit=${JOB_FETCH_LIMIT}",
        "Promise.all", "lastJobsHtml", "lastHostsHtml",
        'id="hssh"', "Host settings", 'data-host-action', "editHost", "saveHost",
        "downloadArtifact", "test_summary", "artifact",
        'local: [4, "local"]',
        'j.state === "local"',
        'rel="icon"', "localLabel", "OS_LABELS", "client_platform",
        "hostOsLabel", "h.scope", "h.os",
    ):
        assert needle in html, needle
    assert (html.index('id="logTitle"') < html.index('class="stats"')
            < html.index('id="jobsTitle"') < html.index('id="hostsTitle"')
            < html.index('id="newJobPanel"') < html.index('</main>'))


def test_dashboard_friendly_controls_and_responsive_layout(http_call):
    code, html = http_call("GET", "/")
    assert code == 200
    for needle in (
        'id="conn"', 'id="refreshNow"', 'id="autoRefresh"', 'id="search"',
        'id="tokToggle"', 'type="password"', 'class="stats"', 'data-filter="active"',
        "aria-pressed", 'id="stat-active"', 'id="notice"', 'id="copyLog"',
        'id="clearLog"', "No jobs match your search or filter.", "setFilter",
        "handleUnauthorized", "Token required", "prefers-reduced-motion",
        "@media (max-width: 720px)", "minmax(0, 1fr)", "Copy log",
        "Search repo, job, host", "Host settings", "autoRefresh", "No workers registered",
        'data-job-action="logs"', 'data-job-action="retry"', "logRequestId",
        "event.target.closest", "actionLabel",
        'id="logDiagnosis"', 'id="liveStatus"', 'aria-label="Selected job log"',
        'id="newJobPanel"', 'id="njRepo"', 'id="njRepoPath"', 'id="njImage"',
        'id="njCommand"', 'id="njInstall"', 'id="njEnv"', 'id="njPreview"',
        'id="njSubmit"', 'id="njClear"', 'id="newJobTemplate"',
        "newJobFromForm", "submitNewJob", "updateNewJobPreview", "retryJob",
        "retry-fix", "renderDiagnosis", "failure-note",
        'id="notifyToggle"', 'id="contrastToggle"', 'id="shortcuts"',
        "toggleNotifications", "applyContrast", "onGlobalKeydown",
        "handleJobTransitions", "jobIdFromHash", "setJobHash",
        "prefers-reduced-motion", "pointer: coarse", "body.high-contrast",
        "focus-visible", "aria-live=\"polite\"", "aria-pressed",
        "eligible worker", "image cached on", "dispatch sync-agent",
        "Retry with fix", "Keyboard shortcuts",
    ):
        assert needle in html, needle
    assert '<pre id="log" tabindex="0" aria-label="Selected job log">' in html


def test_dashboard_favicon(http_call):
    code, html = http_call("GET", "/")
    assert code == 200 and 'href="/favicon.svg"' in html
    code, svg = http_call("GET", "/favicon.svg")
    assert code == 200 and "<svg" in svg and 'aria-label="dispatch"' in svg


def test_public_host_scope_and_os(http_call):
    for name, labels, ssh_host in (
        ("local-hub", ["linux"], "user@localhost"),
        ("win-box", ["windows"], "user@worker.example"),
        ("mac-box", ["darwin", "macos"], "user@127.0.0.1"),
        ("custom-box", ["custom"], "box.example"),
    ):
        code, _ = http_call("POST", "/v1/hosts",
                            {"name": name, "labels": labels, "ssh_host": ssh_host})
        assert code == 201
    _, body = http_call("GET", "/v1/hosts")
    hosts = {host["name"]: host for host in body["hosts"]}
    assert (hosts["local-hub"]["scope"], hosts["local-hub"]["os"]) == ("local", "linux")
    assert (hosts["win-box"]["scope"], hosts["win-box"]["os"]) == ("remote", "windows")
    assert (hosts["mac-box"]["scope"], hosts["mac-box"]["os"]) == ("local", "macos")
    assert (hosts["custom-box"]["scope"], hosts["custom-box"]["os"]) == ("remote", "unknown")


def test_client_platform_public_and_validation(http_call, manager):
    code, job = http_call("POST", "/v1/jobs",
                          dict(SPEC, tree_id="platform-1", client_platform="MacOS"))
    assert code == 202 and job["state"] == "local"
    stored = http_call("GET", "/v1/jobs/" + job["id"])[1]
    assert stored["client_platform"] == "macos"
    assert manager.store.get_job(job["id"])["client_platform"] == "macos"
    assert http_call("POST", "/v1/jobs",
                     dict(SPEC, tree_id="platform-2", client_platform=123))[0] == 400
    assert http_call("POST", "/v1/jobs",
                     dict(SPEC, tree_id="platform-3", client_platform="x" * 33))[0] == 400


def test_jobs_sorting_and_elapsed(http_call, manager, monkeypatch):
    monkeypatch.setattr("dispatch.server.time.time", lambda: 1000.0)

    def make(job_id, state, created, updated, duration=None):
        manager.store.create_job({
            "id": job_id, "repo": "r", "cmd": '["x"]', "image": "i",
            "state": state, "created": created, "updated": updated,
            "duration": duration,
        })

    make("a", "done", 100, 110, 7)       # elapsed = finished duration 7
    make("b", "running", 800, 800)       # elapsed = now - created = 200
    make("c", "queued", 990, 990)        # elapsed = now - created = 10
    make("d", "cancelled", 400, 405)     # elapsed = updated - created = 5

    _, listing = http_call("GET", "/v1/jobs")
    assert [j["id"] for j in listing["jobs"]] == ["a", "d", "b", "c"]
    assert {j["id"]: j["elapsed"] for j in listing["jobs"]} == {
        "a": 7.0, "b": 200.0, "c": 10.0, "d": 5.0,
    }

    _, by_added = http_call("GET", "/v1/jobs?sort=created&order=desc")
    assert [j["id"] for j in by_added["jobs"]] == ["c", "b", "d", "a"]
    _, by_elapsed = http_call("GET", "/v1/jobs?sort=elapsed&order=asc")
    assert [j["id"] for j in by_elapsed["jobs"]] == ["d", "a", "c", "b"]
    _, by_elapsed_desc = http_call("GET", "/v1/jobs?sort=elapsed&order=desc")
    assert [j["id"] for j in by_elapsed_desc["jobs"]] == ["b", "c", "a", "d"]

    assert http_call("GET", "/v1/jobs?sort=state")[0] == 400
    assert http_call("GET", "/v1/jobs?order=sideways")[0] == 400
    _, single = http_call("GET", "/v1/jobs/b")
    assert single["elapsed"] == 200.0


def test_jobs_limit_slices_before_public_build_and_total_matching(http_call, manager, monkeypatch):
    for index in range(1, 6):
        even = index % 2 == 0
        manager.store.create_job({
            "id": "job-%d" % index, "repo": "other" if index == 3 else "r",
            "repo_path": "/b" if even else "/a", "cmd": "[]", "image": "i",
            "host": "worker-c" if even else None,
            "state": "failed" if index == 5 else "done",
            "created": float(index), "updated": float(index),
            "duration": None,
            "logs": "SDK directory is not writable" if index == 5 else "done log " * 100,
        })
    seen = []
    original_public = manager.public

    def counting_public(job, *args, **kwargs):
        seen.append(job["id"])
        return original_public(job, *args, **kwargs)

    monkeypatch.setattr(manager, "public", counting_public)
    code, body = http_call("GET", "/v1/jobs?sort=created&order=desc&limit=2")
    assert code == 200
    assert body["total_matching"] == 5
    assert [job["id"] for job in body["jobs"]] == ["job-5", "job-4"]
    assert seen == ["job-5", "job-4"]
    assert body["jobs"][0]["failure"]["kind"] == "environment"

    seen.clear()
    code, body = http_call("GET", "/v1/jobs?repo=other&limit=1")
    assert code == 200 and body["total_matching"] == 1
    assert [job["id"] for job in body["jobs"]] == ["job-3"]
    assert seen == ["job-3"]

    code, body = http_call("GET", "/v1/jobs?repo_path=/b&host=worker-c&state=done&order=desc&limit=1")
    assert code == 200 and body["total_matching"] == 2
    assert [job["id"] for job in body["jobs"]] == ["job-4"]
    _, body = http_call("GET", "/v1/jobs?since=3.5&order=asc")
    assert [job["id"] for job in body["jobs"]] == ["job-4", "job-5"]
    assert body["total_matching"] == 2
    _, body = http_call("GET", "/v1/jobs?sort=elapsed&order=asc&limit=1")
    assert body["total_matching"] == 5
    assert [job["id"] for job in body["jobs"]] == ["job-1"]
    _, body = http_call("GET", "/v1/jobs?sort=elapsed&order=desc&limit=1")
    assert body["total_matching"] == 5
    assert [job["id"] for job in body["jobs"]] == ["job-5"]
    assert body["jobs"][0]["failure"]["kind"] == "environment"


def test_add_host_validation_duplicate_and_public_view(http_call):
    assert http_call("POST", "/v1/hosts", {})[0] == 400
    assert http_call("POST", "/v1/hosts", {"name": "bad", "ssh_host": "-oProxyCommand=x"})[0] == 400
    assert http_call("POST", "/v1/hosts", {"name": "bad", "ssh_host": "no spaces"})[0] == 400
    assert http_call("POST", "/v1/hosts", {"name": "bad", "ssh_host": 123})[0] == 400
    code, body = http_call("POST", "/v1/hosts", {"name": "worker-c", "slots": 2, "labels": ["linux"]})
    assert code == 201 and body["token"] and body["slots"] == 2
    assert http_call("POST", "/v1/hosts", {"name": "worker-c"})[0] == 409
    _, hosts = http_call("GET", "/v1/hosts")
    assert hosts["hosts"][0]["name"] == "worker-c"
    assert "token" not in hosts["hosts"][0]


def test_host_settings_ssh_target_and_update(http_call):
    code, added = http_call("POST", "/v1/hosts", {
        "name": "worker-b", "slots": 2, "labels": ["linux"], "uid": 1000,
        "ssh_host": "user@worker-b.example.ts.net",
        "workspace_root": "/home/worker/dispatch/ws",
    })
    assert code == 201 and added["ssh_host"] == "user@worker-b.example.ts.net"
    _, hosts = http_call("GET", "/v1/hosts")
    assert hosts["hosts"][0]["ssh_host"] == "user@worker-b.example.ts.net"

    code, updated = http_call("PATCH", "/v1/hosts/worker-b", {
        "ssh_host": "worker.example", "labels": ["linux", "gpu"], "slots": 3,
        "uid": 1001, "workspace_root": "/srv/dispatch/ws",
    })
    assert code == 200
    assert updated["ssh_host"] == "worker.example"
    assert updated["labels"] == ["gpu", "linux"]
    assert updated["slots"] == 3 and updated["uid"] == 1001
    assert updated["workspace_root"] == "/srv/dispatch/ws"
    _, host = http_call("GET", "/v1/hosts")
    assert host["hosts"][0]["ssh_host"] == "worker.example"


def test_host_update_validation_and_unknown(http_call, host):
    assert http_call("PATCH", "/v1/hosts/nope", {"ssh_host": "x"})[0] == 404
    assert http_call("PATCH", "/v1/hosts/worker-c", [])[0] == 400
    for payload in (
        {"ssh_host": ""}, {"ssh_host": 123}, {"ssh_host": "-oProxyCommand=x"},
        {"ssh_host": "no spaces"}, {"labels": "linux"}, {"labels": [1]},
        {"slots": 0}, {"slots": "x"}, {"uid": -1}, {"uid": "x"},
        {"workspace_root": 123}, {},
    ):
        assert http_call("PATCH", "/v1/hosts/worker-c", payload)[0] == 400, payload
    code, updated = http_call("PATCH", "/v1/hosts/worker-c", {"ssh_host": "100.64.0.5"})
    assert code == 200 and updated["ssh_host"] == "100.64.0.5"


def test_host_update_store_error_is_reported(http_call, host, manager, monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("bad host settings")

    monkeypatch.setattr(manager.store, "update_host", boom)
    code, body = http_call("PATCH", "/v1/hosts/worker-c", {"ssh_host": "100.64.0.5"})
    assert code == 400 and "bad host settings" in body["error"]


def test_submit_includes_host_ssh_target(http_call):
    _, added = http_call("POST", "/v1/hosts", {
        "name": "worker-b", "slots": 1, "labels": ["linux"],
        "ssh_host": "user@worker-b.example.ts.net"})
    http_call("POST", "/v1/hosts/worker-b/heartbeat", {"running": []},
              hdr(added["token"]))
    _, job = http_call("POST", "/v1/jobs", SPEC)
    assert job["host"] == "worker-b"
    assert job["ssh_host"] == "user@worker-b.example.ts.net"
    _, fetched = http_call("GET", "/v1/jobs/" + job["id"])
    assert fetched["ssh_host"] == "user@worker-b.example.ts.net"


def test_host_drain_undrain_and_unknown(http_call, host):
    assert http_call("POST", "/v1/hosts/nope/drain")[0] == 404
    assert http_call("POST", "/v1/hosts/worker-c/drain")[1]["status"] == "draining"
    assert http_call("POST", "/v1/hosts/worker-c/undrain")[1]["status"] == "ready"


def test_submit_requires_fields(http_call):
    assert http_call("POST", "/v1/jobs", {"repo": "x"})[0] == 400


def test_darwin_job_runs_locally(http_call):
    code, job = http_call("POST", "/v1/jobs", {"repo": "app", "cmd": ["xcodebuild"],
                                               "image": "none", "needs": ["darwin"]})
    assert code == 202 and job["state"] == "local"
    code, body = http_call("POST", "/v1/jobs/%s/local-result" % job["id"],
                           {"exit": 0, "duration": 1.5, "logs": "Xcode"})
    assert code == 200 and body["state"] == "done" and body["exit_code"] == 0
    assert http_call("POST", "/v1/jobs/%s/local-result" % job["id"], {"exit": 0})[0] == 409


def test_submit_falls_back_to_local_without_live_workers(http_call):
    code, job = http_call("POST", "/v1/jobs", SPEC)
    assert code == 202 and job["state"] == "local"


def test_submit_rotates_across_idle_workers(http_call):
    for name in ("alpha", "beta"):
        code, added = http_call("POST", "/v1/hosts",
                                {"name": name, "slots": 2, "labels": ["linux"]})
        assert code == 201
        code, _ = http_call("POST", "/v1/hosts/%s/heartbeat" % name, {"running": []},
                            hdr(added["token"]))
        assert code == 200
    placed = []
    for index in range(4):
        code, job = http_call("POST", "/v1/jobs", dict(
            SPEC, repo="rotate-%d" % index, tree_id="rotate-%d" % index))
        assert code == 202 and job["state"] == "pending_sync"
        placed.append(job["host"])
    assert placed == ["alpha", "beta", "alpha", "beta"]


def test_submit_placement_serializes_and_rotates(manager, monkeypatch):
    manager.store.add_host("alpha", ["linux"], 2, "ta", 1000)
    manager.store.add_host("beta", ["linux"], 2, "tb", 1000)
    for name in ("alpha", "beta"):
        manager.store.touch_host(name, time.time(), "/ws", backend="docker",
                                 protocol=2, running=[])
    original = server_mod.scheduler.decide
    active = peak = 0
    guard = threading.Lock()

    def slow_decide(*args, **kwargs):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        try:
            return original(*args, **kwargs)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(server_mod.scheduler, "decide", slow_decide)

    def submit(index):
        job, code, error = manager.submit(dict(
            SPEC, repo="concurrent-%d" % index, tree_id="concurrent-%d" % index))
        assert code == 202 and error is None
        return job["host"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        placed = list(pool.map(submit, range(2)))
    assert peak == 1
    assert sorted(placed) == ["alpha", "beta"]


def test_queued_jobs_use_global_lru_placement(http_call, manager):
    tokens = {}
    for name, workspace in (("alpha", "/ws-alpha"), ("beta", "/ws-beta")):
        code, added = http_call("POST", "/v1/hosts", {
            "name": name, "slots": 2, "labels": ["linux"],
            "workspace_root": workspace})
        assert code == 201
        tokens[name] = added["token"]
        code, _ = http_call("POST", "/v1/hosts/%s/heartbeat" % name,
                            {"running": []}, hdr(added["token"]))
        assert code == 200
        http_call("POST", "/v1/hosts/%s/drain" % name)
    for host, stamp in (("alpha", 100.0), ("beta", 50.0)):
        manager.store.create_job({
            "id": "bld-seed-" + host, "repo": "seed-" + host,
            "cmd": '["x"]', "image": "i", "needs": '["linux"]',
            "tree_id": "seed-" + host, "state": "done", "host": host,
            "created": stamp, "updated": stamp})
    code, job = http_call("POST", "/v1/jobs", dict(
        SPEC, repo="queued-lru", tree_id="queued-lru", where="remote"))
    assert code == 202 and job["state"] == "queued"
    for name in ("alpha", "beta"):
        assert http_call("POST", "/v1/hosts/%s/undrain" % name)[0] == 200
    assert http_call("POST", "/v1/hosts/alpha/heartbeat",
                     {"running": []}, hdr(tokens["alpha"]))[0] == 200
    stored = manager.store.get_job(job["id"])
    assert stored["state"] == "pending_sync"
    assert stored["host"] == "beta"
    assert stored["workspace"] == "/ws-beta/" + job["id"]


def test_submit_remote_without_live_workers_queues(http_call):
    code, job = http_call("POST", "/v1/jobs", dict(SPEC, where="remote", tree_id="remote"))
    assert code == 202 and job["state"] == "queued"


def test_submit_pinned_host_outage_reroutes_then_falls_back_local(http_call, manager):
    http_call("POST", "/v1/hosts", {"name": "worker-c", "slots": 1, "labels": ["linux"]})
    http_call("POST", "/v1/hosts", {"name": "worker-a", "slots": 1, "labels": ["linux"]})
    manager.store.touch_host("worker-c", 1.0)
    manager.store.touch_host("worker-a", time.time())
    code, job = http_call("POST", "/v1/jobs", dict(SPEC, host="worker-c", tree_id="reroute"))
    assert code == 202 and job["state"] == "pending_sync" and job["host"] == "worker-a"
    manager.store.touch_host("worker-a", 1.0)
    code, local = http_call("POST", "/v1/jobs", dict(SPEC, host="worker-c", tree_id="local"))
    assert code == 202 and local["state"] == "local"


def test_local_failure_is_failed_and_unknown_job(http_call):
    _, job = http_call("POST", "/v1/jobs", {"repo": "app", "cmd": ["x"],
                                            "image": "none", "needs": ["darwin"]})
    code, body = http_call("POST", "/v1/jobs/%s/local-result" % job["id"], {"exit": 2})
    assert code == 200 and body["state"] == "failed" and body["exit_code"] == 2
    assert http_call("POST", "/v1/jobs/nope/local-result", {"exit": 0})[0] == 404


def test_remote_job_needs_sync_then_lease(http_call, host, job):
    assert job["state"] == "pending_sync" and job["host"] == "worker-c"
    assert job["workspace"].startswith("/ws/")
    assert http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})[0] == 200
    assert http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})[0] == 409
    code, body = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    lease = body["lease"]
    assert code == 200 and lease["job"] == job["id"] and lease["uid"] == 1000
    assert lease["cmd"] == ["pytest", "-q"]
    _, again = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert again["lease"] is None


def test_heartbeat_requires_valid_host_token(http_call, host):
    assert http_call("POST", "/v1/hosts/worker-c/heartbeat", {})[0] == 401
    assert http_call("POST", "/v1/hosts/worker-c/heartbeat", {}, hdr("wrong"))[0] == 401
    assert http_call("POST", "/v1/hosts/ghost/heartbeat", {}, hdr(host["token"]))[0] == 404


def test_heartbeat_renews_running_lease(http_call, host, job, manager):
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    manager.store.update_job(job["id"], lease_until=1)
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [job["id"]]}, hdr(host["token"]))
    assert manager.store.get_job(job["id"])["lease_until"] > 1


def test_log_and_finish_lifecycle(http_call, host, manager):
    job = running_job(http_call, host)
    assert http_call("POST", "/v1/attempts/%s/log" % job["id"], {"chunk": "hello "}, hdr(host["token"]))[0] == 200
    code, body = http_call("POST", "/v1/attempts/%s/finish" % job["id"],
                           {"exit": 0, "duration": 2.0, "logs": "world"}, hdr(host["token"]))
    assert code == 200 and body["state"] == "done"
    assert manager.store.get_job(job["id"])["logs"] == "hello world"
    _, ignored = http_call("POST", "/v1/attempts/%s/finish" % job["id"],
                           {"exit": 0}, hdr(host["token"]))
    assert ignored["ignored"] == "done"
    assert http_call("POST", "/v1/attempts/%s/log" % job["id"], {}, hdr("bad"))[0] == 401
    assert http_call("POST", "/v1/attempts/nope/log", {"chunk": "x"}, hdr(host["token"]))[0] == 404


def test_result_cache_hit_and_failed_not_cached(http_call, host):
    job = running_job(http_call, host)
    http_call("POST", "/v1/attempts/%s/finish" % job["id"],
              {"exit": 0, "duration": 3.0, "logs": "51 passed"}, hdr(host["token"]))
    code, cached = http_call("POST", "/v1/jobs", SPEC)
    assert code == 202 and cached["cache_hit"] is True and cached["exit_code"] == 0
    _, failed = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="other"))
    http_call("POST", "/v1/jobs/%s/ready" % failed["id"], {})
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    http_call("POST", "/v1/attempts/%s/finish" % failed["id"],
              {"exit": 1, "duration": 1.0}, hdr(host["token"]))
    _, retried = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="other"))
    assert retried["state"] != "done" or retried["cache_hit"] is False


def test_queued_job_leasable_when_host_appears(http_call, manager):
    code, job = http_call("POST", "/v1/jobs", dict(SPEC, where="remote"))
    assert code == 202 and job["state"] == "queued"
    _, host_body = http_call("POST", "/v1/hosts", {"name": "worker-c", "slots": 1,
                                                   "ssh_host": "user@worker-c.tail.example"})
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host_body["token"]))
    assert beat["lease"] is None
    assert manager.store.get_job(job["id"])["state"] == "pending_sync"
    assert http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})[0] == 200
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host_body["token"]))
    assert beat["lease"]["job"] == job["id"]
    running = manager.store.get_job(job["id"])
    assert running["state"] == "running"
    assert running["ssh_host"] == "user@worker-c.tail.example"


def test_cancel_retry_and_unknown(http_call, host, job):
    code, body = http_call("DELETE", "/v1/jobs/%s" % job["id"])
    assert code == 200 and body["state"] == "cancelled"
    assert http_call("DELETE", "/v1/jobs/%s" % job["id"])[0] == 409
    code, body = http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    assert code == 200 and body["state"] == "queued" and body["attempts"] == 0
    assert http_call("POST", "/v1/jobs/nope/retry", {})[0] == 404
    assert http_call("DELETE", "/v1/jobs/nope")[0] == 404


def test_cancel_local_job_is_rejected_and_result_recorded(http_call):
    code, local = http_call("POST", "/v1/jobs", SPEC)
    assert code == 202 and local["state"] == "local"
    code, body = http_call("DELETE", "/v1/jobs/%s" % local["id"])
    assert code == 409 and "requester" in body["error"]
    assert http_call("GET", "/v1/jobs/%s" % local["id"])[1]["state"] == "local"
    code, body = http_call("POST", "/v1/jobs/%s/local-result" % local["id"],
                           {"exit": 0, "duration": 1, "logs": "ok"})
    assert code == 200 and body["state"] == "done"


def test_stale_host_is_reported_as_stale(http_call, host, manager):
    manager.store.touch_host("worker-c", 1)
    out = manager.hosts()[0]
    assert out["status"] == "stale"
    assert manager.store.get_host("worker-c")["status"] == "ready"


def test_reap_requeues_then_fails(manager):
    manager.store.create_job({"id": "bld-r", "repo": "r", "cmd": '["x"]', "image": "i",
                              "needs": '["linux"]', "requested": "auto", "tree_id": "t",
                              "caches": "[]", "state": "running", "host": "worker-c",
                              "workspace": "/ws/bld-r", "timeout_s": 60, "created": 1,
                              "updated": 1, "lease_until": 1, "attempts": 0})
    changed = manager.reap(now=100)
    assert changed[0]["state"] == "local" and changed[0]["attempts"] == 1
    manager.store.update_job("bld-r", state="running", lease_until=1)
    changed = manager.reap(now=200)
    assert changed[0]["state"] == "failed"
    assert "lost lease" in changed[0]["error"]


def test_retry_rejected_while_running(http_call, host):
    active = running_job(http_call, host)
    assert http_call("POST", "/v1/jobs/%s/retry" % active["id"], {})[0] == 409


def test_status_and_metrics(http_call, host, job):
    code, status = http_call("GET", "/v1/status")
    assert code == 200 and status["version"] and status["hosts"][0]["name"] == "worker-c"
    code, metrics = http_call("GET", "/v1/metrics")
    assert code == 200 and 'dispatch_jobs{state="pending_sync"} 1' in metrics
    assert 'dispatch_hosts{host="worker-c",status="ready"} 1' in metrics


def test_client_auth_enforced(tmp_path):
    manager = Manager(Store(str(tmp_path / "a.db")), token="s3cret")
    srv, _ = make_server(port=0, manager=manager)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]

    def call(method, path, body=None, token=None):
        data = json.dumps(body).encode() if body else None
        request = urllib.request.Request(base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    try:
        assert call("GET", "/v1/status")[0] == 401
        assert call("GET", "/v1/status", token="s3cret")[0] == 200
        assert call("POST", "/v1/jobs", {"repo": "x", "cmd": ["y"], "image": "z"})[0] == 401
        assert call("POST", "/v1/hosts", {"name": "h"})[0] == 401
        code, body = call("POST", "/v1/hosts", {"name": "h"}, token="s3cret")
        assert code == 201 and body["token"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_cancel_is_propagated_on_heartbeat(http_call, host, manager):
    job = running_job(http_call, host)
    http_call("DELETE", "/v1/jobs/%s" % job["id"])
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat",
                        {"running": [job["id"]]}, hdr(host["token"]))
    assert beat["cancel"] == [job["id"]]
    assert manager.store.get_job(job["id"])["cancel_ack"] == 0


def test_cancel_retry_waits_for_worker_ack(http_call, host, manager):
    job = running_job(http_call, host)
    assert http_call("DELETE", "/v1/jobs/%s" % job["id"])[0] == 200
    assert manager.store.get_job(job["id"])["cancel_ack"] == 0
    code, body = http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    assert code == 409
    assert body["error"] == "worker is still stopping the cancelled job; retry shortly"
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat",
                        {"running": [job["id"]]}, hdr(host["token"]))
    assert beat["cancel"] == [job["id"]]
    assert manager.store.get_job(job["id"])["cancel_ack"] == 0
    code, body = http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    assert code == 409
    assert body["error"] == "worker is still cleaning up the previous job; retry shortly"
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert manager.store.get_job(job["id"])["cancel_ack"] == 1
    code, body = http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    assert code == 200 and body["state"] == "queued"
    assert manager.store.get_job(job["id"])["cancel_ack"] == 1


def test_retry_cancelled_requires_ack_for_stale_or_missing_worker(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.touch_host("worker-c", time.time())
    for job_id, host in (("stale", "worker-c"), ("missing", "ghost")):
        manager.store.create_job({"id": job_id, "repo": "r", "cmd": "[]", "image": "i",
                                  "state": "running", "host": host, "created": 1, "updated": 1})
        assert manager.cancel(job_id)[1] == 200
    manager.store.touch_host("worker-c", 1)
    assert manager.retry("stale")[1] == 409
    assert manager.retry("missing")[1] == 409
    assert manager.ack_cancel("missing")[1] == 200
    assert manager.retry("missing")[1] == 200


def test_retry_race_does_not_clobber_changed_job(manager, monkeypatch):
    manager.store.create_job({"id": "race", "repo": "r", "cmd": "[]", "image": "i",
                              "state": "done", "exit_code": 0, "logs": "keep",
                              "created": 1, "updated": 1})
    original = manager.store.requeue_job

    def racing_requeue(job_id, expected_state, now):
        manager.store.update_job(job_id, state="running")
        return original(job_id, expected_state, now)

    monkeypatch.setattr(manager.store, "requeue_job", racing_requeue)
    _, code, error = manager.retry("race")
    assert code == 409 and "job state changed" in error["error"]
    stored = manager.store.get_job("race")
    assert stored["state"] == "running" and stored["logs"] == "keep"


def test_ack_cancel_route_allows_operator_recovery_after_crash(http_call, host, manager):
    job = running_job(http_call, host)
    assert http_call("DELETE", "/v1/jobs/%s" % job["id"])[0] == 200
    code, body = http_call("POST", "/v1/jobs/%s/ack-cancel" % job["id"], {})
    assert code == 409 and "still live" in body["error"]
    assert manager.store.get_job(job["id"])["cancel_ack"] == 0
    manager.store.touch_host("worker-c", 1)
    assert http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})[0] == 409
    code, body = http_call("POST", "/v1/jobs/%s/ack-cancel" % job["id"], {})
    assert code == 200 and body["state"] == "cancelled"
    assert manager.store.get_job(job["id"])["cancel_ack"] == 1
    manager.store.touch_host("worker-c", time.time())
    assert http_call("POST", "/v1/jobs/%s/ack-cancel" % job["id"], {})[0] == 200
    assert http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})[0] == 200
    assert http_call("POST", "/v1/jobs/nope/ack-cancel", {})[0] == 404
    _, other = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="not-cancelled"))
    assert http_call("POST", "/v1/jobs/%s/ack-cancel" % other["id"], {})[0] == 409


def test_ack_cancel_state_race_is_not_clobbered(manager, monkeypatch):
    manager.store.create_job({"id": "ack-race", "repo": "r", "cmd": "[]", "image": "i",
                              "state": "cancelled", "host": "worker-c", "cancel_ack": 0,
                              "created": 1, "updated": 1})
    original = manager.store.ack_cancel

    def racing_ack(job_id, now, stale_before):
        manager.store.update_job(job_id, state="running")
        return original(job_id, now, stale_before)

    monkeypatch.setattr(manager.store, "ack_cancel", racing_ack)
    _, code, error = manager.ack_cancel("ack-race")
    assert code == 409 and error["error"] == "job is not cancelled"
    assert manager.store.get_job("ack-race")["state"] == "running"


def test_ack_cancel_race_error_branches(manager, monkeypatch):
    for job_id in ("ack-same-state", "ack-deleted"):
        manager.store.create_job({"id": job_id, "repo": "r", "cmd": "[]", "image": "i",
                                  "state": "cancelled", "host": "worker-c", "cancel_ack": 0,
                                  "created": 1, "updated": 1})
    monkeypatch.setattr(manager.store, "ack_cancel", lambda *args: None)
    _, code, error = manager.ack_cancel("ack-same-state")
    assert code == 409 and error["error"] == "job state changed; refresh and retry"
    manager.store.create_job({"id": "ack-already", "repo": "r", "cmd": "[]", "image": "i",
                              "state": "cancelled", "host": "worker-c", "cancel_ack": 1,
                              "created": 1, "updated": 1})
    assert manager.ack_cancel("ack-already")[1] == 200

    def delete_row(job_id, now, stale_before):
        manager.store._write("DELETE FROM jobs WHERE id=?", (job_id,))
        return None

    monkeypatch.setattr(manager.store, "ack_cancel", delete_row)
    assert manager.ack_cancel("ack-deleted")[1] == 404


def test_ack_cancel_heartbeat_refresh_is_atomic(manager, monkeypatch):
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.touch_host("worker-c", 1)
    manager.store.create_job({"id": "atomic-ack", "repo": "r", "cmd": "[]", "image": "i",
                              "state": "cancelled", "host": "worker-c", "cancel_ack": 0,
                              "created": 1, "updated": 1})
    original = manager.store.ack_cancel

    def refreshing_ack(job_id, now, stale_before):
        manager.store.touch_host("worker-c", now)
        return original(job_id, now, stale_before)

    monkeypatch.setattr(manager.store, "ack_cancel", refreshing_ack)
    _, code, error = manager.ack_cancel("atomic-ack")
    assert code == 409 and "still live" in error["error"]
    assert manager.store.get_job("atomic-ack")["cancel_ack"] == 0
    assert manager.retry("atomic-ack")[1] == 409


def test_retry_race_preserves_new_attempt_artifacts(manager, monkeypatch, tmp_path):
    import os

    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    manager.store.create_job({"id": "artifact-race", "repo": "r", "cmd": "[]", "image": "i",
                              "state": "done", "artifacts": '[{"size": 3}]',
                              "created": 1, "updated": 1})
    path = manager._artifact_path("artifact-race")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"new-attempt")
    original = manager.store.requeue_job

    def racing_requeue(job_id, expected_state, now):
        manager.store.update_job(job_id, state="running", artifacts='[{"size": 99}]')
        return original(job_id, expected_state, now)

    monkeypatch.setattr(manager.store, "requeue_job", racing_requeue)
    removed = []
    monkeypatch.setattr(manager, "_remove_artifact", removed.append)
    _, code, _ = manager.retry("artifact-race")
    assert code == 409 and not removed
    with open(path, "rb") as handle:
        assert handle.read() == b"new-attempt"
    stored = manager.store.get_job("artifact-race")
    assert stored["state"] == "running" and stored["artifacts"] == '[{"size": 99}]'


def test_log_is_capped(http_call, host, manager):
    manager.cfg["max_log_bytes"] = 20
    job = running_job(http_call, host)
    http_call("POST", "/v1/attempts/%s/log" % job["id"], {"chunk": "x" * 50},
              hdr(host["token"]))
    _, body = http_call("GET", "/v1/jobs/" + job["id"])
    assert "[log truncated" in body["logs"]
    assert body["logs"].endswith("x" * 20)  # errors at the log tail survive


def test_lease_and_assignment_races_are_safe(http_call, host, manager, monkeypatch):
    monkeypatch.setattr(manager.store, "claim_ready", lambda *a, **k: False)
    _, job = http_call("POST", "/v1/jobs", SPEC)
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert beat["lease"] is None

    http_call("POST", "/v1/hosts/worker-c/drain")
    _, queued = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="queued-race",
                                                  where="remote"))
    assert queued["state"] == "queued"
    http_call("POST", "/v1/hosts/worker-c/undrain")
    monkeypatch.setattr(manager.store, "assign_queued", lambda *a, **k: False)
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert beat["lease"] is None


def test_reap_purges_old_terminal_jobs(manager):
    manager.cfg["job_ttl"] = 10
    manager.store.create_job({"id": "bld-old", "repo": "r", "cmd": '["x"]', "image": "i",
                              "needs": '["linux"]', "requested": "auto", "tree_id": "t",
                              "caches": "[]", "state": "done", "updated": 1.0})
    manager.reap(now=100)
    assert manager.store.get_job("bld-old") is None


def test_heartbeat_ignores_jobs_from_other_hosts(http_call, host):
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat",
                        {"running": ["nope", "bld-other"]}, hdr(host["token"]))
    assert beat["cancel"] == []


def test_workspace_root_comes_from_the_host(http_call, host, manager):
    http_call("POST", "/v1/hosts/worker-c/heartbeat",
              {"running": [], "workspace_root": "/srv/dispatch/ws"}, hdr(host["token"]))
    assert manager.store.get_host("worker-c")["workspace_root"] == "/srv/dispatch/ws"
    _, job = http_call("POST", "/v1/jobs", SPEC)
    assert job["workspace"] == "/srv/dispatch/ws/" + job["id"]
    assert http_call("POST", "/v1/jobs/%s/ready" % job["id"],
                     {"workspace": "/srv/dispatch/ws/" + job["id"]})[0] == 200
    _, other = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="other-ws"))
    bad = http_call("POST", "/v1/jobs/%s/ready" % other["id"],
                    {"workspace": "/srv/elsewhere/" + other["id"]})
    assert bad[0] == 400


def test_same_repo_jobs_serialise_per_host(http_call, host, manager):
    _, first = http_call("POST", "/v1/jobs", SPEC)
    http_call("POST", "/v1/jobs/%s/ready" % first["id"], {})
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    _, second = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="second-tree",
                                                  where="remote"))
    assert second["state"] == "queued"          # repo is busy on the only host
    http_call("POST", "/v1/attempts/%s/finish" % first["id"], {"exit": 0}, hdr(host["token"]))
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert beat["lease"] is None
    assert manager.store.get_job(second["id"])["state"] == "pending_sync"
    assert http_call("POST", "/v1/jobs/%s/ready" % second["id"], {})[0] == 200
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host["token"]))
    assert beat["lease"]["job"] == second["id"]


def test_stale_pre_execution_jobs_are_failed(manager):
    manager.cfg["stale_after"] = 10
    manager.store.create_job({"id": "bld-stale", "repo": "r", "cmd": '["x"]', "image": "i",
                              "needs": '["linux"]', "tree_id": "t", "state": "queued",
                              "created": 1.0, "updated": 1.0})
    changed = manager.reap(now=100)
    assert changed[0]["state"] == "failed" and "stale" in changed[0]["error"]


def test_reap_fails_orphaned_local_job_after_timeout_grace(manager):
    manager.cfg["stale_after"] = 10
    manager.store.create_job({
        "id": "bld-local-stale", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "tree_id": "t", "state": "local", "created": 1.0,
        "updated": 1.0, "timeout_s": 60,
    })
    assert manager.reap(now=130) == []
    assert manager.store.get_job("bld-local-stale")["state"] == "local"
    changed = manager.reap(now=132)
    assert changed[0]["state"] == "failed"
    assert "local" in changed[0]["error"]
    assert changed[0]["finished_at"] == 132


def test_request_body_limit(http_call, manager):
    manager.cfg["max_body_bytes"] = 16
    code, body = http_call("POST", "/v1/jobs", SPEC)
    assert code == 413 and "body larger" in body["error"]
    code, body = http_call("PATCH", "/v1/hosts/worker-c", {"ssh_host": "x" * 100})
    assert code == 413 and "body larger" in body["error"]


def test_host_rotation_invalidates_the_old_token(http_call, host):
    code, rotated = http_call("POST", "/v1/hosts/worker-c/rotate")
    assert code == 200 and rotated["token"] != host["token"]
    old = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert old[0] == 401
    new = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                    hdr(rotated["token"]))
    assert new[0] == 200
    assert http_call("POST", "/v1/hosts/ghost/rotate")[0] == 404


def test_host_removal_requeues_its_jobs_and_refuses_running_work(http_call, host, manager):
    _, job = http_call("POST", "/v1/jobs", SPEC)
    assert job["state"] == "pending_sync"
    code, body = http_call("DELETE", "/v1/hosts/worker-c")
    assert code == 200 and body["removed"] == "worker-c"
    assert manager.store.get_host("worker-c") is None
    assert manager.store.get_job(job["id"])["state"] == "queued"
    assert manager.store.get_job(job["id"])["host"] is None
    assert http_call("DELETE", "/v1/hosts/worker-c")[0] == 404


def test_queued_same_repo_waits_for_busy_host(http_call):
    # host with two slots so the queued job is otherwise eligible
    _, body = http_call("POST", "/v1/hosts", {"name": "mac", "slots": 2,
                                              "labels": ["linux"]})
    token = body["token"]
    http_call("POST", "/v1/hosts/mac/heartbeat", {"running": []}, hdr(token))
    _, first = http_call("POST", "/v1/jobs", SPEC)
    http_call("POST", "/v1/jobs/%s/ready" % first["id"], {})
    http_call("POST", "/v1/hosts/mac/heartbeat", {"running": []}, hdr(token))  # lease first
    http_call("POST", "/v1/hosts/mac/drain")
    _, second = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="queued-busy",
                                                  where="remote"))
    assert second["state"] == "queued"
    http_call("POST", "/v1/hosts/mac/undrain")
    _, beat = http_call("POST", "/v1/hosts/mac/heartbeat",
                        {"running": [first["id"]]}, hdr(token))
    assert beat["lease"] is None
    assert http_call("GET", "/v1/jobs/" + second["id"])[1]["state"] == "queued"


def test_ready_same_repo_is_not_leased_while_busy(http_call, host):
    _, first = http_call("POST", "/v1/jobs", SPEC)
    http_call("POST", "/v1/jobs/%s/ready" % first["id"], {})
    _, second = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="ready-busy"))
    http_call("POST", "/v1/jobs/%s/ready" % second["id"], {})
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    leased = beat["lease"]["job"]
    other = second["id"] if leased == first["id"] else first["id"]
    http_call("POST", "/v1/attempts/%s/finish" % leased, {"exit": 0}, hdr(host["token"]))
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert beat["lease"]["job"] == other


def test_remove_host_refuses_running_jobs(http_call, host):
    running_job(http_call, host)
    code, body = http_call("DELETE", "/v1/hosts/worker-c")
    assert code == 409 and "running" in body["error"]


def test_ready_job_waits_when_repo_busy_and_slot_free(http_call):
    _, body = http_call("POST", "/v1/hosts", {"name": "mac", "slots": 2,
                                              "labels": ["linux"]})
    token = body["token"]
    http_call("POST", "/v1/hosts/mac/heartbeat", {"running": []}, hdr(token))
    _, first = http_call("POST", "/v1/jobs", SPEC)
    http_call("POST", "/v1/jobs/%s/ready" % first["id"], {})
    _, second = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="second-ready"))
    http_call("POST", "/v1/jobs/%s/ready" % second["id"], {})
    _, beat = http_call("POST", "/v1/hosts/mac/heartbeat", {"running": []}, hdr(token))
    leased = beat["lease"]["job"]
    other = second["id"] if leased == first["id"] else first["id"]
    _, beat = http_call("POST", "/v1/hosts/mac/heartbeat",
                        {"running": [leased]}, hdr(token))
    assert beat["lease"] is None          # free slot, but the repo is already running
    http_call("POST", "/v1/attempts/%s/finish" % leased, {"exit": 0}, hdr(token))
    _, beat = http_call("POST", "/v1/hosts/mac/heartbeat", {"running": []}, hdr(token))
    assert beat["lease"]["job"] == other


def test_env_services_validation(http_call):
    service = {"name": "db", "image": "postgres:18", "ready": "pg_isready"}
    for field, value in (
            ("env", []), ("env", {"BAD-NAME": "x"}), ("env", {"A": 1}),
            ("install", "x"), ("install", [1]), ("install", [""]),
            ("services", {}), ("services", [1]),
            ("services", [dict(service, unknown=True)]),
            ("services", [dict(service, name="Bad")]),
            ("services", [dict(service, ready="")])):
        code, body = http_call("POST", "/v1/jobs", dict(SPEC, **{field: value}))
        assert code == 400 and "error" in body


def test_env_services_lease_public_and_retry(http_call, host, manager):
    service = {"name": "db", "image": "postgres:18", "env": {"MODE": "service-secret"},
               "ready": ["pg_isready"]}
    code, job = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="env-services", env={"A": "job-secret"}, services=[service]))
    assert code == 202
    stored = manager.store.get_job(job["id"])
    assert json.loads(stored["env"]) == {"A": "job-secret"}
    assert json.loads(stored["services"])[0]["name"] == "db"
    public = http_call("GET", "/v1/jobs/" + job["id"])[1]
    assert "env" not in public and public["env_keys"] == ["A"]
    assert public["services"] == [{
        "name": "db", "image": "postgres:18", "env_keys": ["MODE"]}]
    assert ("job-secret" not in json.dumps(public)
            and "service-secret" not in json.dumps(public))
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2},
                     hdr(host["token"]))[1]
    assert beat["lease"]["env"] == {"A": "job-secret"}
    assert beat["lease"]["services"][0]["ready"] == ["pg_isready"]
    assert beat["lease"]["generation"] == 1
    http_call("POST", "/v1/attempts/%s/finish" % job["id"], {"exit": 0}, hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    retried = manager.store.get_job(job["id"])
    assert json.loads(retried["env"]) == {"A": "job-secret"}
    assert json.loads(retried["services"])[0]["name"] == "db"
    assert retried["generation"] == 2 and retried["services_state"] == "[]"
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2}, hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    second = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2},
                       hdr(host["token"]))[1]["lease"]
    assert second["env"] == {"A": "job-secret"}
    assert second["services"][0]["name"] == "db"
    assert second["generation"] == 2


def test_manager_cache_key_includes_env_and_services(manager):
    now = time.time()
    manager.store.create_job({
        "id": "cached-env", "repo": SPEC["repo"], "cmd": json.dumps(SPEC["cmd"]),
        "image": SPEC["image"], "needs": json.dumps(sorted(SPEC["needs"])),
        "tree_id": SPEC["tree_id"], "env": json.dumps({"A": "one"}, sort_keys=True),
        "services": "[]", "state": "done", "exit_code": 0, "updated": now,
    })
    missed, _, _ = manager.submit(dict(SPEC, env={"A": "two"}))
    assert missed["cache_hit"] == 0
    hit, _, _ = manager.submit(dict(SPEC, env={"A": "one"}))
    assert hit["cache_hit"] == 1


def test_install_lease_public_and_retry(http_call, host, manager):
    install = ["sdkmanager --install 'platforms;android-37.1'"]
    code, job = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="install-plan", install=install))
    assert code == 202
    stored = manager.store.get_job(job["id"])
    assert json.loads(stored["install"]) == install
    public = http_call("GET", "/v1/jobs/" + job["id"])[1]
    assert public["install"] == install
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2},
                     hdr(host["token"]))[1]
    assert beat["lease"]["install"] == install and beat["lease"]["generation"] == 1
    http_call("POST", "/v1/attempts/%s/finish" % job["id"], {"exit": 0}, hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    retried = manager.store.get_job(job["id"])
    assert json.loads(retried["install"]) == install and retried["generation"] == 2
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2},
              hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    second = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2},
                       hdr(host["token"]))[1]["lease"]
    assert second["install"] == install and second["generation"] == 2


def test_manager_cache_key_includes_install(manager):
    now = time.time()
    manager.store.create_job({
        "id": "cached-install", "repo": SPEC["repo"], "cmd": json.dumps(SPEC["cmd"]),
        "image": SPEC["image"], "needs": json.dumps(sorted(SPEC["needs"])),
        "tree_id": SPEC["tree_id"], "install": json.dumps(["apt-get update"]),
        "state": "done", "exit_code": 0, "updated": now,
    })
    missed, _, _ = manager.submit(dict(SPEC, install=["apt-get install -y jq"]))
    assert missed["cache_hit"] == 0
    hit, _, _ = manager.submit(dict(SPEC, install=["apt-get update"]))
    assert hit["cache_hit"] == 1


def test_install_placement_requires_docker_and_rejects_local(http_call, manager):
    install = ["apt-get update"]
    code, native = http_call("POST", "/v1/hosts", {"name": "native-install",
                                                    "labels": ["linux"]})
    assert code == 201
    http_call("POST", "/v1/hosts/native-install/heartbeat",
              {"running": [], "backend": "native"}, hdr(native["token"]))
    code, queued = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="install-native", install=install))
    assert code == 202 and queued["state"] == "queued"
    code, error = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="install-local", where="local", install=install))
    assert code == 400 and error["error"] == "install requires a Docker worker"
    # A legacy/manual ready install job must never be leased to a native host.
    now = time.time()
    manager.store.create_job({
        "id": "native-install-ready", "repo": "install-repo", "cmd": json.dumps(SPEC["cmd"]),
        "image": SPEC["image"], "needs": '["linux"]', "tree_id": "t",
        "caches": "[]", "requested": "auto", "state": "ready", "host": "native-install",
        "workspace": "/ws/native-install-ready", "install": json.dumps(install),
        "timeout_s": 60, "created": now, "updated": now,
    })
    assert http_call("POST", "/v1/hosts/native-install/heartbeat",
                     {"running": [], "backend": "native"},
                     hdr(native["token"]))[1]["lease"] is None
    http_call("POST", "/v1/hosts/native-install/heartbeat",
              {"running": [], "backend": "native"}, hdr(native["token"]))
    assert manager.store.get_job(queued["id"])["state"] == "queued"
    code, docker = http_call("POST", "/v1/hosts", {"name": "docker-install",
                                                    "labels": ["linux"]})
    assert code == 201
    http_call("POST", "/v1/hosts/docker-install/heartbeat",
              {"running": [], "backend": "docker",
               "inventory": {"agent_version": "2.5.0",
                             "features": ["docker", "install"]}},
              hdr(docker["token"]))
    assert manager.store.get_job(queued["id"])["state"] == "pending_sync"
    http_call("POST", "/v1/jobs/%s/ready" % queued["id"], {})
    lease = http_call("POST", "/v1/hosts/docker-install/heartbeat", {"running": []},
                      hdr(docker["token"]))[1]["lease"]
    assert lease["install"] == install and lease["generation"] == 1


def test_repo_path_and_job_filter_validation(manager, http_call, monkeypatch):
    for value in (123, "x" * 4097):
        assert http_call("POST", "/v1/jobs", dict(SPEC, repo_path=value))[0] == 400
    with pytest.raises(ValueError, match="limit"):
        manager.jobs(limit=0)
    with pytest.raises(ValueError, match="since"):
        manager.jobs(since=True)
    for job_id, state, host, created in (
            ("done-job", "done", "worker-c", 1.0),
            ("queued-job", "queued", None, 2.0)):
        manager.store.create_job({"id": job_id, "repo": "r", "cmd": "[]", "image": "i",
                                  "state": state, "host": host, "created": created,
                                  "updated": created})
    assert [job["id"] for job in manager.jobs(state="done")] == ["done-job"]
    assert [job["id"] for job in manager.jobs(host="worker-c")] == ["done-job"]
    assert [job["id"] for job in manager.jobs(since=1.5)] == ["queued-job"]
    assert len(manager.jobs(limit=1)) == 1
    monkeypatch.setattr(manager, "jobs", lambda **kwargs: [])
    assert http_call("GET", "/v1/jobs?limit=0")[0] == 400


def test_service_placement_backend_heartbeat_and_early_rejection(http_call, manager):
    service = {"name": "db", "image": "postgres:18", "ready": "pg_isready"}
    code, native = http_call("POST", "/v1/hosts", {"name": "native", "labels": ["linux"]})
    assert code == 201 and native["backend"] == "docker"
    code, _ = http_call("POST", "/v1/hosts/native/heartbeat",
                        {"running": [], "backend": "native"}, hdr(native["token"]))
    assert code == 200
    assert manager.store.get_host("native")["backend"] == "native"
    assert manager.public_host(manager.store.get_host("native"))["backend"] == "native"
    assert http_call("POST", "/v1/hosts/native/heartbeat",
                     {"running": [], "backend": "bogus"}, hdr(native["token"]))[0] == 400

    code, queued = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="service-native", services=[service]))
    assert code == 202 and queued["state"] == "queued"
    code, error = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="service-local", where="local", services=[service]))
    assert code == 400 and error["error"] == "services require a Docker worker"
    http_call("POST", "/v1/hosts/native/heartbeat",
              {"running": [], "backend": "native"}, hdr(native["token"]))
    assert manager.store.get_job(queued["id"])["state"] == "queued"

    code, docker = http_call("POST", "/v1/hosts", {"name": "docker", "labels": ["linux"]})
    assert code == 201
    http_call("POST", "/v1/hosts/docker/heartbeat",
              {"running": [], "backend": "docker"}, hdr(docker["token"]))
    assert manager.store.get_job(queued["id"])["state"] == "pending_sync"
    http_call("POST", "/v1/jobs/%s/ready" % queued["id"], {})
    lease = http_call("POST", "/v1/hosts/docker/heartbeat", {"running": []},
                      hdr(docker["token"]))[1]["lease"]
    assert lease["services"][0]["name"] == "db" and lease["generation"] == 1


def test_service_memory_budget_validation(http_call):
    service = {"name": "db", "image": "postgres:18", "ready": "pg_isready"}
    code, error = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="memory-small", services=[service], memory_mb=15))
    assert code == 400 and "8 MiB per container" in error["error"]
    code, _ = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="memory-valid", services=[service], memory_mb=16))
    assert code == 202
    code, local = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="memory-no-services", where="local", memory_mb=1))
    assert code == 202 and local["state"] == "local"


def test_service_state_route_public_redaction_and_metrics(http_call, host, manager):
    service = {"name": "db", "image": "postgres:18", "env": {"MODE": "service-secret"},
               "ready": ["pg_isready"]}
    job = running_job(http_call, host, dict(
        SPEC, tree_id="service-states", env={"A": "job-secret"}, services=[service]))
    path = "/v1/attempts/%s/services" % job["id"]
    report = {"services": [{"name": "db", "state": "ready"}]}
    assert manager.record_service_state(job["id"], [], "worker-c")[1] == 400
    assert http_call("POST", path, report)[0] == 401
    assert http_call("POST", path, report, hdr("wrong"))[0] == 401
    _, other = http_call("POST", "/v1/hosts", {"name": "other"})
    assert http_call("POST", path, report, hdr(other["token"]))[0] == 404
    invalid = (
        [], {"services": {}}, {"services": [1]},
        {"services": [{"name": "Bad", "state": "ready"}]},
        {"services": [{"name": "db", "state": "bogus"}]},
        {"services": [{"name": "db", "state": []}]},
        {"services": [{"name": "db", "state": {}}]},
        {"services": [{"name": "db", "state": "ready", "detail": 1}]},
        {"services": [{"name": "db", "state": "ready", "detail": "x" * 1001}]},
        {"services": [{"name": "db", "state": "ready", "extra": 1}]},
        {"services": [{"name": "db", "state": "ready"}] * 9},
    )
    for body in invalid:
        assert http_call("POST", path, body, hdr(host["token"]))[0] == 400, body
    expected_states = {"starting": "starting", "ready": "ready", "unhealthy": "unhealthy",
                       "stopped": "unhealthy", "failed": "failed"}
    for state in ("starting", "ready", "unhealthy", "stopped", "failed"):
        code, _ = http_call("POST", path, {"services": [
            {"name": "db", "state": state, "detail": "probe detail"}]}, hdr(host["token"]))
        assert code == 200
        stored = manager.store.get_job(job["id"])
        assert json.loads(stored["services_state"])[0]["state"] == expected_states[state]
    public = http_call("GET", "/v1/jobs/" + job["id"])[1]
    assert public["env_keys"] == ["A"]
    assert public["services"][0]["env_keys"] == ["MODE"]
    assert public["service_status"][0]["state"] == "failed"
    assert "job-secret" not in json.dumps(public)
    assert "service-secret" not in json.dumps(public)
    metrics = http_call("GET", "/v1/metrics")[1]
    assert "# TYPE dispatch_jobs_with_services gauge" in metrics
    assert "dispatch_jobs_with_services 1" in metrics
    http_call("POST", "/v1/attempts/%s/finish" % job["id"], {"exit": 0}, hdr(host["token"]))
    code, ignored = http_call("POST", path, report, hdr(host["token"]))
    assert code == 200 and ignored["ignored"] == "done"
    assert json.loads(manager.store.get_job(job["id"])["services_state"])[0]["state"] == "failed"


def test_reaper_service_job_waits_for_docker_and_increments_generation(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "t1", 1000, "/ws")
    manager.store.add_host("worker-a", ["linux"], 1, "t2", 1000, "/ws", backend="native")
    manager.store.touch_host("worker-c", 1000)
    manager.store.touch_host("worker-a", 1000)
    service = {"name": "db", "image": "postgres:18", "ready": "pg_isready"}
    manager.store.create_job({
        "id": "bld-service-retry", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "requested": "auto", "tree_id": "t", "caches": "[]",
        "services": json.dumps([service]), "state": "running", "host": "worker-c",
        "workspace": "/ws/bld-service-retry", "timeout_s": 60, "created": 1,
        "updated": 1, "lease_until": 1, "attempts": 0})
    changed = manager.reap(now=100)
    assert changed[0]["state"] == "queued" and changed[0]["host"] is None
    assert changed[0]["generation"] == 2 and changed[0]["services_state"] == "[]"
    manager.store.add_host("worker-d", ["linux"], 1, "t3", 1000, "/ws")
    manager.store.touch_host("worker-d", time.time())
    manager.heartbeat({"running": [], "protocol": 2,
                       "inventory": {"agent_version": "2.5.0",
                                     "features": ["docker", "install"]}}, "worker-d")
    assert manager.store.get_job("bld-service-retry")["state"] == "pending_sync"


def test_reaper_install_job_waits_for_docker_and_increments_generation(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "t1", 1000, "/ws")
    manager.store.add_host("worker-a", ["linux"], 1, "t2", 1000, "/ws", backend="native")
    manager.store.touch_host("worker-c", 1000)
    manager.store.touch_host("worker-a", 1000)
    manager.store.create_job({
        "id": "bld-install-retry", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "requested": "auto", "tree_id": "t", "caches": "[]",
        "install": json.dumps(["apt-get update"]), "state": "running", "host": "worker-c",
        "workspace": "/ws/bld-install-retry", "timeout_s": 60, "created": 1,
        "updated": 1, "lease_until": 1, "attempts": 0})
    changed = manager.reap(now=100)
    assert changed[0]["state"] == "queued" and changed[0]["host"] is None
    assert changed[0]["generation"] == 2
    manager.store.add_host("worker-d", ["linux"], 1, "t3", 1000, "/ws")
    manager.store.touch_host("worker-d", time.time())
    manager.heartbeat({"running": [], "protocol": 2,
                       "inventory": {"agent_version": "2.5.0",
                                     "features": ["docker", "install"]}}, "worker-d")
    assert manager.store.get_job("bld-install-retry")["state"] == "pending_sync"


def test_public_metadata_handles_legacy_invalid_values(manager):
    def create(job_id, **over):
        base = {"id": job_id, "repo": "r", "cmd": "[]", "image": "i",
                "state": "queued", "created": 1, "updated": 1}
        base.update(over)
        return manager.store.create_job(base)

    first = create("legacy-invalid", env="not-json", services="{}", services_state="bad",
                   install="bad")
    second = create("legacy-shapes", env="[]",
                    services='[1, {"name": "db", "env": ["secret"]}]')
    first_public = manager.public(first)
    assert first_public["env_keys"] == [] and first_public["services"] == []
    assert first_public["service_status"] == []
    assert first_public["install"] == []
    second_public = manager.public(second)
    assert second_public["env_keys"] == []
    assert second_public["services"] == [{
        "name": "db", "image": None, "env_keys": []}]


def test_ready_service_job_is_not_leased_by_native_host(manager):
    host = manager.store.add_host("native-ready", ["linux"], 1, "token",
                                  backend="native")
    manager.store.touch_host("native-ready", time.time())
    service = {"name": "db", "image": "postgres:18", "ready": "pg_isready"}
    manager.store.create_job({
        "id": "native-service-ready", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "services": json.dumps([service]), "state": "ready",
        "host": "native-ready", "created": 1, "updated": 1})
    assert manager._lease(manager.store.get_host("native-ready"), time.time()) is None
    assert manager.store.get_job("native-service-ready")["state"] == "ready"


def test_manager_cache_key_includes_caches_cpus_and_memory(manager):
    now = time.time()
    caches = [{"path": "target", "key": "rust"}]

    def done(job_id, **over):
        base = {"id": job_id, "repo": SPEC["repo"], "cmd": json.dumps(SPEC["cmd"]),
                "image": SPEC["image"], "needs": json.dumps(sorted(SPEC["needs"])),
                "tree_id": SPEC["tree_id"], "caches": "[]", "state": "done",
                "exit_code": 0, "duration": 1.0, "created": now, "updated": now}
        base.update(over)
        manager.store.create_job(base)

    done("cache-base")
    hit, _, _ = manager.submit(SPEC)
    assert hit["cache_hit"] == 1
    miss, _, _ = manager.submit(dict(SPEC, caches=caches))
    assert miss["cache_hit"] == 0
    done("cache-resources", caches=json.dumps(caches, sort_keys=True),
         cpus=2.0, memory_mb=512)
    hit, _, _ = manager.submit(dict(SPEC, caches=caches, cpus=2, memory_mb=512))
    assert hit["cache_hit"] == 1
    for over in ({"cpus": 1, "memory_mb": 512}, {"cpus": 2, "memory_mb": 256}):
        miss, _, _ = manager.submit(dict(SPEC, caches=caches, **over))
        assert miss["cache_hit"] == 0


def test_attempt_generation_rejects_stale_updates(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "token")
    manager.store.create_job({
        "id": "bld-stale", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "running", "host": "worker-c", "generation": 2,
        "logs": "new-attempt", "created": 1, "updated": 1})
    calls = [
        lambda: manager.append_log("bld-stale", "old", "worker-c", generation=1),
        lambda: manager.finish("bld-stale", {"exit": 0}, "worker-c", generation=1),
        lambda: manager.record_service_state(
            "bld-stale", {"services": []}, "worker-c", generation=1),
        lambda: manager.store_artifact("bld-stale", b"data", "worker-c", generation=1),
        lambda: manager.append_log("bld-stale", "missing", "worker-c"),
    ]
    for call in calls:
        _, code, error = call()
        assert code == 409 and "generation" in error["error"]
    stored = manager.store.get_job("bld-stale")
    assert stored["state"] == "running" and stored["logs"] == "new-attempt"
    assert stored["artifacts"] == "[]" and stored["services_state"] == "[]"
    _, code, _ = manager.finish("bld-stale", {"exit": 0}, "worker-c", generation=2)
    assert code == 200 and manager.store.get_job("bld-stale")["state"] == "done"
    assert manager.finish("bld-stale", {"exit": 1}, "worker-c", generation=1)[1] == 409


def test_public_sidecar_redacts_probe_and_ready_secrets(http_call, host, manager):
    service = {"name": "db", "image": "postgres:18",
               "env": {"PASSWORD": "ready-secret"}, "ready": ["echo", "ready-secret"]}
    job = running_job(http_call, host, dict(
        SPEC, tree_id="sidecar-redaction", env={"A": "job-secret"}, services=[service]))
    path = "/v1/attempts/%s/services" % job["id"]
    code, _ = http_call("POST", path, {"generation": 1, "services": [
        {"name": "db", "state": "unhealthy", "detail": "probe-output-job-secret"}]},
        hdr(host["token"]))
    assert code == 200
    public = http_call("GET", "/v1/jobs/" + job["id"])[1]
    serialized = json.dumps(public)
    assert "job-secret" not in serialized and "ready-secret" not in serialized
    assert "probe-output-job-secret" not in serialized
    assert "ready" not in public["services"][0]
    assert public["service_status"] == [{"name": "db", "state": "unhealthy"}]
    assert "detail" not in public["service_status"][0]


def test_attempt_generation_validation_rejects_bad_types(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "token")
    manager.store.create_job({
        "id": "bld-gen-types", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "running", "host": "worker-c", "created": 1, "updated": 1})
    for bad in (True, "abc", 1.5, [1], {}, float("inf"), float("nan"), 0,
                10**100, 1e308):
        _, code, error = manager.finish("bld-gen-types", {"exit": 0}, "worker-c",
                                        generation=bad)
        assert code == 400 and error["error"] == "generation must be an integer"
    stored = manager.store.get_job("bld-gen-types")
    assert stored["state"] == "running"


def test_attempt_cas_conflicts_return_409(manager, tmp_path, monkeypatch):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    manager.store.add_host("worker-c", ["linux"], 1, "token")
    manager.store.create_job({
        "id": "bld-cas", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "running", "host": "worker-c", "created": 1, "updated": 1})
    monkeypatch.setattr(manager.store, "update_job_cas", lambda *a, **k: None)
    assert manager.append_log("bld-cas", "x", "worker-c")[1:] == (
        409, {"error": "attempt state or generation changed"})
    assert manager.record_service_state("bld-cas", {"services": []}, "worker-c")[1:] == (
        409, {"error": "attempt state or generation changed"})
    assert manager.finish("bld-cas", {"exit": 0}, "worker-c")[1:] == (
        409, {"error": "attempt state or generation changed"})
    assert manager.store_artifact("bld-cas", b"abc", "worker-c")[1:] == (
        409, {"error": "attempt state or generation changed"})


def test_remove_artifact_valid_invalid_and_oserror(manager, tmp_path, monkeypatch):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    assert manager._remove_artifact("../bad") is False
    assert manager._remove_artifact("missing") is True
    path = manager._artifact_path("present")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"x")
    assert manager._remove_artifact("present") is True
    assert not os.path.exists(path)

    def denied(path):
        raise OSError("denied")

    monkeypatch.setattr(os, "remove", denied)
    assert manager._remove_artifact("present") is False


def test_public_skips_non_dict_and_unsafe_service_state_entries(manager):
    job = manager.store.create_job({
        "id": "bld-svc-state", "repo": "r", "cmd": "[]", "image": "i",
        "state": "done", "created": 1, "updated": 1,
        "services_state": json.dumps([
            1, {"name": "db", "state": "ready", "detail": "secret"},
            {"name": "db", "state": "bogus"}, {"state": "ready"},
            {"name": "db", "state": []}, {"name": "db", "state": {}}])})
    public = manager.public(job)
    assert public["service_status"] == [{"name": "db", "state": "ready"}]


def test_legacy_protocol_waits_for_retry_and_public_host_exposes_protocol(manager):
    manager.store.add_host("legacy", ["linux"], 1, "legacy-token", 1000, "/ws")
    manager.store.touch_host("legacy", time.time())

    def make(job_id, host_name, generation, created):
        return manager.store.create_job({
            "id": job_id, "repo": job_id, "cmd": '["x"]', "image": "i",
            "state": "ready", "host": host_name, "generation": generation,
            "created": created, "updated": created,
        })

    make("bld-gen1", "legacy", 1, 1)
    make("bld-gen2", "legacy", 2, 2)
    payload, code, _ = manager.heartbeat({"running": []}, "legacy")
    assert code == 200 and payload["lease"]["job"] == "bld-gen1"
    assert manager.store.get_job("bld-gen2")["state"] == "ready"
    assert manager.finish("bld-gen1", {"exit": 0}, "legacy")[1] == 200
    payload, code, _ = manager.heartbeat({"running": []}, "legacy")
    assert code == 200 and payload["lease"] is None
    assert manager.store.get_job("bld-gen2")["state"] == "ready"
    for bad in (True, "2", 1.5, 0, None):
        assert manager.heartbeat({"running": [], "protocol": bad}, "legacy")[1] == 400
    assert manager.public_host(manager.store.get_host("legacy"))["protocol"] == 1

    manager.store.add_host("modern", ["linux"], 1, "modern-token", 1000, "/ws")
    manager.store.touch_host("modern", time.time(), protocol=2)
    make("bld-modern-gen2", "modern", 2, 3)
    lease = manager._lease(manager.store.get_host("modern"), time.time())
    assert lease["job"] == "bld-modern-gen2" and lease["generation"] == 2
    assert manager.public_host(manager.store.get_host("modern"))["protocol"] == 2


def test_retry_and_lease_wait_for_reported_worker_cleanup(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.create_job({
        "id": "bld-cleanup", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "done", "host": "worker-c", "created": 1, "updated": 1,
    })
    manager.heartbeat({"running": ["bld-cleanup"], "protocol": 2}, "worker-c")
    _, code, error = manager.retry("bld-cleanup")
    assert code == 409
    assert error["error"] == "worker is still cleaning up the previous job; retry shortly"
    manager.heartbeat({"running": [], "protocol": 2}, "worker-c")
    assert manager.retry("bld-cleanup")[1] == 200

    manager.heartbeat({"running": ["bld-cleanup"], "protocol": 2}, "worker-c")
    assert manager.store.get_job("bld-cleanup")["state"] == "queued"
    manager.heartbeat({"running": [], "protocol": 2}, "worker-c")
    assert manager.store.get_job("bld-cleanup")["state"] == "pending_sync"
    assert manager.ready("bld-cleanup", {})[1] == 200
    payload, code, _ = manager.heartbeat(
        {"running": ["bld-cleanup"], "protocol": 2}, "worker-c")
    assert code == 200 and payload["lease"] is None
    assert manager.store.get_job("bld-cleanup")["state"] == "ready"
    payload, code, _ = manager.heartbeat({"running": [], "protocol": 2}, "worker-c")
    assert code == 200 and payload["lease"]["generation"] == 2


def test_local_attempt_generation_is_enforced(manager, tmp_path, monkeypatch):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")

    def make(job_id, generation):
        return manager.store.create_job({
            "id": job_id, "repo": "r", "cmd": '["x"]', "image": "i",
            "state": "local", "generation": generation, "logs": "keep",
            "created": 1, "updated": 1,
        })

    stale = make("bld-local-stale", 2)
    assert manager.local_result(stale["id"], {"exit": 0, "generation": 1})[1] == 409
    assert manager.local_result(stale["id"], {"exit": 0})[1] == 409
    original_cas = manager.store.update_job_cas
    monkeypatch.setattr(manager.store, "update_job_cas", lambda *args: None)
    assert manager.local_result(stale["id"], {"exit": 0, "generation": 2})[1] == 409
    monkeypatch.setattr(manager.store, "update_job_cas", original_cas)
    payload, code, _ = manager.local_result(
        stale["id"], {"exit": 0, "generation": 2, "logs": "new"})
    assert code == 200 and payload["state"] == "done" and payload["logs"] == "keepnew"
    assert manager.public(stale)["generation"] == 2

    legacy = make("bld-local-legacy", 1)
    assert manager.local_result(legacy["id"], {"exit": 0})[1] == 200

    artifact_job = make("bld-local-artifact-gen", 2)
    path = manager._artifact_path(artifact_job["id"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"old-live")
    monkeypatch.setattr(manager.store, "update_job_cas", lambda *args: None)
    assert manager.store_local_artifact(
        artifact_job["id"], b"new", generation=2)[1] == 409
    with open(path, "rb") as handle:
        assert handle.read() == b"old-live"
    assert not os.path.exists(path + ".tmp")
    monkeypatch.setattr(manager.store, "update_job_cas", original_cas)
    assert manager.store_local_artifact(
        artifact_job["id"], b"stale", generation=1)[1] == 409
    assert manager.store_local_artifact(
        artifact_job["id"], b"new", generation=2)[1] == 200
    with open(path, "rb") as handle:
        assert handle.read() == b"new"


def test_local_artifact_route_accepts_generation(http_call, manager, tmp_path):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    manager.store.create_job({
        "id": "bld-local-route", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "local", "generation": 2, "created": 1, "updated": 1,
    })
    body = {"data": base64.b64encode(b"route").decode("ascii"), "generation": 2}
    assert http_call("POST", "/v1/jobs/bld-local-route/local-artifact", body)[0] == 200
    body["generation"] = 1
    assert http_call("POST", "/v1/jobs/bld-local-route/local-artifact", body)[0] == 409


def test_artifact_staging_preserves_live_file_on_cas_and_replace_errors(
        manager, tmp_path, monkeypatch):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.create_job({
        "id": "bld-artifact-race", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "running", "host": "worker-c", "created": 1, "updated": 1,
    })
    path = manager._artifact_path("bld-artifact-race")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"old-live")
    original_cas = manager.store.update_job_cas
    monkeypatch.setattr(manager.store, "update_job_cas", lambda *args: None)
    assert manager.store_artifact("bld-artifact-race", b"new", "worker-c")[1] == 409
    with open(path, "rb") as handle:
        assert handle.read() == b"old-live"
    assert not os.path.exists(path + ".tmp")
    monkeypatch.setattr(manager.store, "update_job_cas", original_cas)

    manager.store.create_job({
        "id": "bld-artifact-local", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "local", "created": 1, "updated": 1,
    })
    assert manager._store_artifact_data("bld-artifact-local", b"direct")[1] == 200
    with open(manager._artifact_path("bld-artifact-local"), "rb") as handle:
        assert handle.read() == b"direct"

    def fail_replace(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        manager.store_artifact("bld-artifact-race", b"replacement", "worker-c")
    with open(path, "rb") as handle:
        assert handle.read() == b"old-live"
    assert not os.path.exists(path + ".tmp")


def test_retention_rechecks_row_before_removing_artifact(manager, tmp_path, monkeypatch):
    manager.cfg["job_ttl"] = 10
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    manager.store.create_job({
        "id": "bld-retention-race", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "done", "generation": 1, "created": 1, "updated": 1,
        "artifacts": '[{"size": 3}]',
    })
    path = manager._artifact_path("bld-retention-race")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"new-attempt")
    original_list = manager.store.list_jobs
    calls = []

    def racing_list():
        calls.append(1)
        if len(calls) == 2:
            manager.store.update_job("bld-retention-race", state="running", generation=2)
        return original_list()

    monkeypatch.setattr(manager.store, "list_jobs", racing_list)
    manager.reap(now=100)
    with open(path, "rb") as handle:
        assert handle.read() == b"new-attempt"
    stored = manager.store.get_job("bld-retention-race")
    assert stored["state"] == "running" and stored["generation"] == 2


def test_attempt_lock_preserves_concurrent_log_and_finish(manager, monkeypatch):
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.create_job({
        "id": "bld-log-race", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "running", "host": "worker-c", "logs": "", "created": 1, "updated": 1,
    })
    original_cas = manager.store.update_job_cas
    lock_checks, results = [], []
    cas_entered, finish_attempted = threading.Event(), threading.Event()

    def checking_cas(job_id, expected, fields, now):
        lock_checks.append(manager._attempt_lock._is_owned())
        if fields.get("logs") == "chunk":
            cas_entered.set()
            assert finish_attempted.wait(1)
        return original_cas(job_id, expected, fields, now)

    monkeypatch.setattr(manager.store, "update_job_cas", checking_cas)

    def append():
        _, code, error = manager.append_log("bld-log-race", "chunk", "worker-c")
        results.append((code, error))

    def finish():
        finish_attempted.set()
        _, code, error = manager.finish(
            "bld-log-race", {"exit": 0, "logs": "finish"}, "worker-c")
        results.append((code, error))

    first = threading.Thread(target=append)
    second = threading.Thread(target=finish)
    first.start()
    assert cas_entered.wait(1)
    second.start()
    first.join(2)
    second.join(2)
    assert not first.is_alive() and not second.is_alive()
    assert len(results) == 2 and all(code == 200 for code, _ in results)
    assert len(lock_checks) == 2 and all(lock_checks)
    stored = manager.store.get_job("bld-log-race")
    assert stored["state"] == "done" and stored["logs"] == "chunkfinish"


def test_service_state_merge_preserves_terminal_failures(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.create_job({
        "id": "bld-service-merge", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "running", "host": "worker-c", "services_state": "{}",
        "created": 1, "updated": 1,
    })

    def report(state, name="db"):
        return manager.record_service_state(
            "bld-service-merge", {"services": [{"name": name, "state": state}]},
            "worker-c")[1]

    assert report("unhealthy") == 200
    for state in ("stopped", "ready", "starting"):
        assert report(state) == 200
        stored = manager.store.get_job("bld-service-merge")
        assert json.loads(stored["services_state"])[0]["state"] == "unhealthy"
    assert report("failed") == 200
    assert report("ready") == 200
    assert report("starting", name="cache") == 200
    states = {entry["name"]: entry["state"] for entry in json.loads(
        manager.store.get_job("bld-service-merge")["services_state"])}
    assert states == {"db": "failed", "cache": "starting"}

    manager.store.create_job({
        "id": "bld-service-legacy-shape", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "running", "host": "worker-c",
        "services_state": '[1, {"name": "db", "state": "ready"}]',
        "created": 1, "updated": 1,
    })
    assert manager.record_service_state(
        "bld-service-legacy-shape", {"services": [{"name": "db", "state": "stopped"}]},
        "worker-c")[1] == 200
    stored = manager.store.get_job("bld-service-legacy-shape")
    assert json.loads(stored["services_state"])[0] == 1
    assert manager.public(stored)["service_status"] == [{"name": "db", "state": "stopped"}]


def test_malformed_host_running_metadata_is_ignored_for_legacy_rows(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.touch_host("worker-c", time.time())
    manager.store.create_job({
        "id": "bld-legacy-running", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "done", "host": "worker-c", "created": 1, "updated": 1,
    })
    manager.store._write("UPDATE hosts SET running=? WHERE name=?",
                         ("{}", "worker-c"))
    assert manager.retry("bld-legacy-running")[1] == 200


def test_lease_handles_row_deleted_after_claim(manager, monkeypatch):
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.create_job({
        "id": "bld-vanished", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "ready", "host": "worker-c", "created": 1, "updated": 1,
    })
    monkeypatch.setattr(manager.store, "claim_ready", lambda *args: True)
    original_get = manager.store.get_job

    def get_job(job_id):
        return None if job_id == "bld-vanished" else original_get(job_id)

    monkeypatch.setattr(manager.store, "get_job", get_job)
    assert manager._lease(manager.store.get_host("worker-c"), time.time()) is None


def test_artifact_attempt_identity_recheck_and_lease_skip(manager, monkeypatch):
    job = {"id": "bld-identity", "state": "running", "generation": 2}
    original_get = manager.store.get_job
    monkeypatch.setattr(manager.store, "get_job", lambda job_id: None)
    assert manager._remove_artifact_for_attempt(job) is None
    monkeypatch.setattr(manager.store, "get_job",
                        lambda job_id: dict(job, generation=3))
    assert manager._remove_artifact_for_attempt(job) is None
    monkeypatch.setattr(manager.store, "get_job", original_get)

    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.touch_host("worker-c", time.time(), protocol=2)
    manager.store.create_job({
        "id": "bld-lease-identity", "repo": "r", "cmd": '["x"]', "image": "i",
        "state": "ready", "host": "worker-c", "generation": 2,
        "created": 1, "updated": 1,
    })
    monkeypatch.setattr(manager, "_remove_artifact_for_attempt", lambda job: None)
    assert manager._lease(manager.store.get_host("worker-c"), time.time()) is None


def test_inventory_heartbeat_validation_and_public_fields(http_call, host, manager):
    public = http_call("GET", "/v1/hosts")[1]["hosts"]
    worker = next(item for item in public if item["name"] == "worker-c")
    assert worker["agent_version"] == "2.5.0"
    assert worker["features"] == ["docker", "install", "services"]
    assert worker["disk_free_mb"] is None and worker["cache_used_mb"] is None
    assert worker["images"] == []
    inventory = {
        "agent_version": "2.6.0",
        "features": ["install", "docker", "docker"],
        "disk_free_mb": 1234.6,
        "cache_used_mb": 50,
        "images": [
            {"name": "img:1", "id": "sha256:a", "size_mb": 10, "created": 100},
            {"name": "dispatch-deps:x", "id": "sha256:b", "size_mb": 20, "last_used": 77},
        ],
    }
    code, body = http_call("POST", "/v1/hosts/worker-c/heartbeat",
                           {"running": [], "inventory": inventory}, hdr(host["token"]))
    assert code == 200
    worker = next(item for item in http_call("GET", "/v1/hosts")[1]["hosts"]
                  if item["name"] == "worker-c")
    assert worker["agent_version"] == "2.6.0"
    assert worker["features"] == ["docker", "install"]
    assert worker["disk_free_mb"] == 1234 and worker["cache_used_mb"] == 50
    assert worker["images"][0] == {
        "name": "img:1", "id": "sha256:a", "size_mb": 10, "created": 100,
        "last_used": 0, "derived": False}
    assert worker["images"][1] == {
        "name": "dispatch-deps:x", "id": "sha256:b", "size_mb": 20, "created": 0,
        "last_used": 77, "derived": True}
    invalid = [
        "bad",
        {"agent_version": 1}, {"agent_version": "x" * 65},
        {"features": "install"}, {"features": [""]}, {"features": [1]},
        {"features": ["x"] * 33},
        {"disk_free_mb": -1}, {"disk_free_mb": True}, {"disk_free_mb": "1"},
        {"cache_used_mb": float("nan")},
        {"images": {}}, {"images": [1]}, {"images": ["x"] * 201},
        {"images": [{"name": ""}]}, {"images": [{"name": 1}]},
        {"images": [{"name": "x", "id": 1}]}, {"images": [{"name": "x", "id": "i" * 129}]},
        {"images": [{"name": "x", "size_mb": -1}]},
        {"images": [{"name": "x", "size_mb": True}]},
        {"images": [{"name": "x", "created": -1}]},
        {"images": [{"name": "x", "created": "x"}]},
        {"images": [{"name": "x", "last_used": -1}]},
        {"images": [{"name": "x", "last_used": True}]},
    ]
    for value in invalid:
        code, error = http_call("POST", "/v1/hosts/worker-c/heartbeat",
                                {"running": [], "inventory": value}, hdr(host["token"]))
        assert code == 400 and "inventory" in error["error"], value
    manager.store.add_host("legacy", ["linux"], 1, "tok")
    legacy = manager.public_host(manager.store.get_host("legacy"))
    assert legacy["agent_version"] == "" and legacy["features"] == []
    assert legacy["disk_free_mb"] is None and legacy["images"] == []
    manager.store._write("UPDATE hosts SET inventory=? WHERE name=?", ("[]", "legacy"))
    legacy = manager.public_host(manager.store.get_host("legacy"))
    assert legacy["agent_version"] == "" and legacy["features"] == []


def test_public_failure_diagnosis_end_to_end(http_call, host):
    code, job = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="diag-sdk"))
    assert code == 202
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                     hdr(host["token"]))[1]
    assert beat["lease"]["job"] == job["id"]
    logs = ("Failed to install the following SDK components:\n"
            "      platforms;android-37.1 Android SDK Platform 37.1\n"
            "  The SDK directory is not writable (/opt/android-sdk-linux)\n")
    http_call("POST", "/v1/attempts/%s/log" % job["id"],
              {"chunk": logs, "generation": 1}, hdr(host["token"]))
    http_call("POST", "/v1/attempts/%s/finish" % job["id"],
              {"exit": 1, "duration": 1.0, "generation": 1}, hdr(host["token"]))
    public = http_call("GET", "/v1/jobs/" + job["id"])[1]
    failure = public["failure"]
    assert failure["kind"] == "environment"
    assert "platforms;android-37.1" in failure["summary"]
    assert "dispatch retry %s --fix" % job["id"] in failure["hint"]
    assert failure["install"]
    code, cancelled = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="diag-cancel"))
    assert code == 202
    http_call("DELETE", "/v1/jobs/" + cancelled["id"])
    cancelled_public = http_call("GET", "/v1/jobs/" + cancelled["id"])[1]
    assert cancelled_public["failure"]["kind"] == "cancelled"
    code, done = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="diag-done"))
    http_call("POST", "/v1/jobs/%s/ready" % done["id"], {})
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    http_call("POST", "/v1/attempts/%s/finish" % done["id"], {"exit": 0, "duration": 1.0},
              hdr(host["token"]))
    done_public = http_call("GET", "/v1/jobs/" + done["id"])[1]
    assert "failure" not in done_public


def test_queue_reason_paths(manager):
    def reason(job, mgr=None):
        row = {
            "state": "queued", "repo": "r", "needs": '["linux"]', "services": "[]",
            "install": "[]", "generation": 1, "requested_host": "",
        }
        row.update(job)
        return (mgr or manager)._queue_reason(row)

    assert reason({"requested_host": "ghost"}) == "requested worker ghost is offline or stale"
    assert reason({"install": '["x"]'}) == "waiting for a Docker worker with install support"
    assert reason({"services": '["s"]'}) == "waiting for an eligible Docker worker"
    assert reason({}) == "no eligible worker is ready"
    manager.store.add_host("ghost", ["linux"], 1, "g", 1000, "/ws")
    manager.store.set_host_status("ghost", "draining")
    assert reason({"requested_host": "ghost"}) == "requested worker ghost is draining"
    manager.store.add_host("mac", ["linux"], 1, "m", 1000, "/ws", backend="native")
    manager.store.touch_host("mac", time.time(), backend="native")
    assert reason({"services": '["s"]'}) == "waiting for an eligible Docker worker"
    manager.store.add_host("dock", ["linux"], 1, "d", 1000, "/ws")
    manager.store.touch_host("dock", time.time(), backend="docker")
    assert reason({"install": '["x"]'}) == "waiting for a Docker worker with install support"
    assert reason({}) == "waiting for a free worker slot"
    manager.store.touch_host("dock", time.time(), backend="docker",
                            inventory={"features": ["docker", "install"]})
    assert reason({"install": '["x"]'}) == "waiting for a free worker slot"
    # A single eligible worker with a busy repo reports the repository lock.
    other = Manager(Store(":memory:"))
    other.store.add_host("solo", ["linux"], 2, "s", 1000, "/ws")
    other.store.touch_host("solo", time.time(), backend="docker",
                           inventory={"features": ["docker", "install"]})
    other.store.create_job({
        "id": "bld-busy", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "tree_id": "t", "caches": "[]", "state": "running",
        "host": "solo", "workspace": "/ws/bld-busy", "created": time.time(),
        "updated": time.time()})
    assert reason({"requested_host": "solo"}, other) == "waiting for the repository lock on solo"
    # A full single-slot worker has no eligible host at all.
    other.store.update_host("solo", slots=1)
    assert reason({"requested_host": "solo", "repo": "other"}, other) == "no eligible worker is ready"
    queued = other.store.create_job({
        "id": "bld-q", "repo": "other", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "tree_id": "", "caches": "[]", "state": "queued",
        "requested": "auto", "created": time.time(), "updated": time.time()})
    assert other.public(queued)["queue_reason"] == "no eligible worker is ready"


def test_retry_install_override_validation_and_merge(http_call, manager):
    store = manager.store

    def make(job_id, **over):
        base = {
            "id": job_id, "repo": "r", "cmd": '["x"]', "image": "i",
            "needs": '["linux"]', "tree_id": "t", "caches": "[]", "state": "failed",
            "install": json.dumps(["echo a"]), "requested": "auto", "cancel_ack": 1,
            "created": time.time(), "updated": time.time(), "logs": "boom",
        }
        base.update(over)
        return store.create_job(base)

    make("bld-r1")
    code, body = http_call("POST", "/v1/jobs/bld-r1/retry",
                           {"install": ["echo a", "echo b"]})
    assert code == 200 and body["state"] == "queued" and body["generation"] == 2
    assert json.loads(store.get_job("bld-r1")["install"]) == ["echo a", "echo b"]
    make("bld-r2")
    code, body = http_call("POST", "/v1/jobs/bld-r2/retry", {"install": ["echo a"]})
    assert code == 200 and json.loads(store.get_job("bld-r2")["install"]) == ["echo a"]
    make("bld-r3", requested="local")
    code, error = http_call("POST", "/v1/jobs/bld-r3/retry", {"install": ["echo b"]})
    assert code == 400 and "install requires a Docker worker" in error["error"]
    make("bld-r4")
    code, error = http_call("POST", "/v1/jobs/bld-r4/retry", {"install": "echo a"})
    assert code == 400 and "install" in error["error"]
    make("bld-r5")
    assert manager.retry("bld-r5", [])[1] == 400
    assert manager.retry("bld-missing", {})[1] == 404


def test_webhook_terminal_notifications(store, monkeypatch):
    calls = []

    class InlineThread:
        def __init__(self, target=None, args=(), daemon=None, **kwargs):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(server_mod.threading, "Thread", InlineThread)
    manager = Manager(store, webhook_url="http://hook.example/notify")
    monkeypatch.setattr(manager, "_send_webhook", lambda payload: calls.append(payload))
    store.add_host("h", ["linux"], 1, "tok", 1000, "/ws")
    now = time.time()
    store.create_job({
        "id": "bld-fin", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "tree_id": "t", "caches": "[]", "state": "running",
        "host": "h", "workspace": "/ws/bld-fin", "created": now, "updated": now})
    logs = ("Failed to install the following SDK components:\n"
            " platforms;android-37.1\nThe SDK directory is not writable\n")
    manager.finish("bld-fin", {"exit": 1, "duration": 1.0, "logs": logs}, "h")
    payload = calls[-1]
    assert payload["event"] == "job_finished" and payload["state"] == "failed"
    assert payload["failure"]["kind"] == "environment"
    assert "platforms;android-37.1" in payload["text"]
    assert payload["message"] == payload["text"]

    store.create_job({
        "id": "bld-loc", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "tree_id": "t", "caches": "[]", "state": "local",
        "created": now, "updated": now})
    manager.local_result("bld-loc", {"exit": 0, "duration": 1.0, "logs": "ok",
                                     "generation": 1})
    assert calls[-1]["state"] == "done" and calls[-1]["failure"] is None

    store.create_job({
        "id": "bld-can", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "tree_id": "t", "caches": "[]", "state": "queued",
        "requested": "auto", "created": now, "updated": now})
    manager.cancel("bld-can")
    assert calls[-1]["state"] == "cancelled"
    assert calls[-1]["failure"]["kind"] == "cancelled"

    store.create_job({
        "id": "bld-reap", "repo": "r", "cmd": '["x"]', "image": "i",
        "needs": '["linux"]', "tree_id": "t", "caches": "[]", "state": "running",
        "host": "h", "attempts": 1, "lease_until": 1, "created": 1, "updated": 1,
        "workspace": "/ws/bld-reap"})
    manager.reap(now=100)
    assert calls[-1]["job_id"] == "bld-reap" and calls[-1]["state"] == "failed"

    manager._notify_terminal(None)
    manager._notify_terminal({"state": "running"})
    quiet = Manager(store)
    quiet._notify_terminal({"state": "failed", "id": "bld-x"})
    assert len(calls) == 4


def test_send_webhook_posts_json_and_swallows_errors(store, monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, amount=None):
            return b"ok"

    def fake_urlopen(request, timeout):
        seen.update(url=request.full_url, data=request.data, timeout=timeout,
                    method=request.get_method())
        return Response()

    monkeypatch.setattr(server_mod.urllib.request, "urlopen", fake_urlopen)
    manager = Manager(store, webhook_url="http://hook.example/notify")
    manager._send_webhook({"job_id": "bld-1"})
    assert seen["url"] == "http://hook.example/notify"
    assert json.loads(seen["data"].decode()) == {"job_id": "bld-1"}
    assert seen["timeout"] == 5 and seen["method"] == "POST"

    def failing(request, timeout):
        raise OSError("down")

    monkeypatch.setattr(server_mod.urllib.request, "urlopen", failing)
    manager._send_webhook({"job_id": "bld-2"})


def test_jobs_without_tree_id_skip_result_cache(http_call, host):
    spec = {key: value for key, value in SPEC.items() if key != "tree_id"}
    job = running_job(http_call, host, spec)
    http_call("POST", "/v1/attempts/%s/finish" % job["id"], {"exit": 0},
              hdr(host["token"]))
    code, again = http_call("POST", "/v1/jobs", spec)
    assert code == 202 and again["cache_hit"] is False
