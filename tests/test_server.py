import json
import threading
import time
import urllib.error
import urllib.request

import pytest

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
        "/v1/jobs?sort=${sortKey}&order=${sortDir}",
        'id="hssh"', "Host settings", 'data-host-action', "editHost", "saveHost",
        "downloadArtifact", "test_summary", "artifact",
        'local: [4, "local"]',
        'j.state === "local"',
        'rel="icon"', "localLabel", "OS_LABELS", "client_platform",
        "hostOsLabel", "h.scope", "h.os",
    ):
        assert needle in html, needle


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
    assert code == 409 and "worker is still stopping" in body["error"]
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat",
                        {"running": [job["id"]]}, hdr(host["token"]))
    assert beat["cancel"] == [job["id"]]
    assert manager.store.get_job(job["id"])["cancel_ack"] == 0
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
            ("services", {}), ("services", [1]),
            ("services", [dict(service, unknown=True)]),
            ("services", [dict(service, name="Bad")]),
            ("services", [dict(service, ready="")])):
        code, body = http_call("POST", "/v1/jobs", dict(SPEC, **{field: value}))
        assert code == 400 and "error" in body


def test_env_services_lease_public_and_retry(http_call, host, manager):
    service = {"name": "db", "image": "postgres:18", "env": {"MODE": "test"},
               "ready": ["pg_isready"]}
    code, job = http_call("POST", "/v1/jobs", dict(
        SPEC, tree_id="env-services", env={"A": "one"}, services=[service]))
    assert code == 202
    stored = manager.store.get_job(job["id"])
    assert json.loads(stored["env"]) == {"A": "one"}
    assert json.loads(stored["services"])[0]["name"] == "db"
    public = http_call("GET", "/v1/jobs/" + job["id"])[1]
    assert "env" not in public and "services" not in public
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                     hdr(host["token"]))[1]
    assert beat["lease"]["env"] == {"A": "one"}
    assert beat["lease"]["services"][0]["ready"] == ["pg_isready"]
    http_call("POST", "/v1/attempts/%s/finish" % job["id"], {"exit": 0}, hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    retried = manager.store.get_job(job["id"])
    assert json.loads(retried["env"]) == {"A": "one"}
    assert json.loads(retried["services"])[0]["name"] == "db"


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
