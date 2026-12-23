"""Regression tests for the 2026-12-15 code-review fixes."""
import base64
import json
import os

import pytest

from dispatch.server import Manager
from dispatch.store import Store

SPEC = {"repo": "my-app", "cmd": ["pytest", "-q"], "image": "python:3.14-slim",
        "needs": ["linux"], "tree_id": "fixes"}


def hdr(token):
    return {"X-Dispatch-Host-Token": token}


def running_job(http_call, host, spec=None):
    _, job = http_call("POST", "/v1/jobs", spec or SPEC)
    assert http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})[0] == 200
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host["token"]))
    assert beat["lease"]["job"] == job["id"]
    return job


def test_json_bodies_must_be_objects(http_call, host, job):
    for method, path, body in (
        ("POST", "/v1/jobs", []),
        ("POST", "/v1/hosts", []),
        ("POST", "/v1/jobs/%s/ready" % job["id"], []),
        ("POST", "/v1/hosts/worker-c/heartbeat", []),
        ("POST", "/v1/jobs/%s/local-artifact" % job["id"], []),
        ("PATCH", "/v1/hosts/worker-c", []),
    ):
        headers = hdr(host["token"]) if path.endswith("/heartbeat") else None
        code, _ = http_call(method, path, body, headers)
        assert code == 400, (path, code)


def test_submit_validation_matrix(http_call):
    bad = [
        {"repo": [], "cmd": ["x"], "image": "i"},
        {"repo": "r", "cmd": "x", "image": "i"},
        {"repo": "r", "cmd": ["x"], "image": "--privileged"},
        {"repo": "r", "cmd": ["x"], "image": "i", "needs": "linux"},
        {"repo": "r", "cmd": ["x"], "image": "i", "caches": [1]},
        {"repo": "r", "cmd": ["x"], "image": "i", "where": "somewhere"},
        {"repo": "r", "cmd": ["x"], "image": "i", "host": 123},
        {"repo": "r", "cmd": ["x"], "image": "i", "timeout_s": "x"},
        {"repo": "r", "cmd": ["x"], "image": "i", "timeout_s": 0},
        {"repo": "r", "cmd": ["x"], "image": "i", "timeout_s": True},
        {"repo": "r", "cmd": ["x"], "image": "i", "cpus": True},
        {"repo": "r", "cmd": ["x"], "image": "i", "cpus": float("nan")},
        {"repo": "r", "cmd": ["x"], "image": "i", "memory_mb": True},
        {"repo": "r", "cmd": ["x"], "image": "i", "artifacts": "junit.xml"},
    ]
    for body in bad:
        assert http_call("POST", "/v1/jobs", body)[0] == 400, body
    assert http_call("POST", "/v1/jobs", {"repo": "r", "cmd": ["x"],
                                          "image": "i", "timeout_s": None})[0] == 202
    assert http_call("POST", "/v1/jobs", {"repo": "r", "cmd": ["x"],
                                          "image": "i", "timeout_s": 0})[0] == 400


def test_result_validation_and_terminal_logs(http_call, host):
    _, local = http_call("POST", "/v1/jobs", {"repo": "app", "cmd": ["x"],
                                              "image": "none", "needs": ["darwin"]})
    for payload in ({"exit": "abc"}, {"exit": True}, {"duration": "boom"},
                    {"duration": True}, {"duration": -1}, {"logs": 5}):
        assert http_call("POST", "/v1/jobs/%s/local-result" % local["id"],
                         payload)[0] == 400, payload
    code, body = http_call("POST", "/v1/jobs/%s/local-result" % local["id"],
                           {"exit": 0, "duration": 0.2, "logs": "ok"})
    assert code == 200 and body["state"] == "done"

    job = running_job(http_call, host)
    for payload in ({"exit": "abc"}, {"exit": True}, {"duration": "boom"},
                    {"duration": True}, {"duration": -1}, {"logs": 5}):
        assert http_call("POST", "/v1/attempts/%s/finish" % job["id"], payload,
                         hdr(host["token"]))[0] == 400, payload
    assert http_call("POST", "/v1/attempts/%s/log" % job["id"], {"chunk": 5},
                     hdr(host["token"]))[0] == 400
    code, body = http_call("POST", "/v1/attempts/%s/finish" % job["id"],
                           {"exit": 0, "duration": 0.3}, hdr(host["token"]))
    assert code == 200 and body["state"] == "done"
    _, body = http_call("POST", "/v1/attempts/%s/log" % job["id"], {"chunk": "late"},
                        hdr(host["token"]))
    assert body.get("ignored") == "done"
    assert http_call("GET", "/v1/jobs/" + job["id"])[1]["logs"] == ""


def test_manager_non_object_and_validation_paths(manager):
    assert manager.submit([])[1] == 400
    assert manager.add_host([])[1] == 400
    assert manager.update_host("worker-c", [])[1] == 404  # unknown first
    manager.store.add_host("worker-c", ["linux"], 1, "t", 1000, "/ws")
    manager.store.touch_host("worker-c", 1e12)
    assert manager.update_host("worker-c", [])[1] == 400
    assert manager.heartbeat([], "worker-c")[1] == 400
    job, code, _ = manager.submit({"repo": "r", "cmd": ["x"], "image": "i"})
    assert code == 202
    job_id = job["id"]
    assert manager.ready(job_id, [])[1] == 400
    assert manager.ready(job_id, {"workspace": 123})[1] == 400
    manager.store.update_job(job_id, state="local")
    assert manager.local_result(job_id, [])[1] == 400
    manager.store.update_job(job_id, state="running", host="worker-c")
    assert manager.finish(job_id, [], "worker-c")[1] == 400


def test_add_host_and_update_validation(http_call, manager, host):
    bad_hosts = [
        {"name": "bad/name"}, {"name": "bad name"}, {"name": ""}, {"name": []},
        {"name": "labels", "labels": "linux"}, {"name": "labels2", "labels": [""]},
        {"name": "slots-x", "slots": "x"}, {"name": "slots-b", "slots": True},
        {"name": "slots-0", "slots": 0}, {"name": "slots-neg", "slots": -1},
        {"name": "uid-x", "uid": "x"}, {"name": "uid-neg", "uid": -1},
        {"name": "ws", "workspace_root": 123},
    ]
    for body in bad_hosts:
        assert http_call("POST", "/v1/hosts", body)[0] == 400, body
    for body in ({"slots": True}, {"labels": [""]}, {"ssh_host": "bad;rm"}):
        assert http_call("PATCH", "/v1/hosts/worker-c", body)[0] == 400, body
    assert http_call("POST", "/v1/hosts", {"name": "good-host", "labels": [],
                                           "slots": 2, "uid": 0})[0] == 201


def test_heartbeat_validation_and_route_anchor(http_call, host):
    assert http_call("POST", "/evil/heartbeat", {})[0] == 404
    assert http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": "x"},
                     hdr(host["token"]))[0] == 400
    assert http_call("POST", "/v1/hosts/worker-c/heartbeat",
                     {"running": [], "workspace_root": 1}, hdr(host["token"]))[0] == 400
    assert http_call("POST", "/v1/hosts/worker-c/heartbeat", [], hdr(host["token"]))[0] == 400
    assert http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                     hdr(host["token"]))[0] == 200


def test_queued_assignment_uses_host_root_and_slot_load(http_call, manager):
    _, added = http_call("POST", "/v1/hosts", {"name": "custom", "slots": 1,
                                               "labels": ["linux"],
                                               "workspace_root": "/custom/ws"})
    token = added["token"]
    http_call("POST", "/v1/hosts/custom/heartbeat", {"running": []}, hdr(token))
    http_call("POST", "/v1/hosts/custom/drain")
    _, first = http_call("POST", "/v1/jobs", dict(SPEC, where="remote",
                                                  tree_id="custom-1"))
    _, second = http_call("POST", "/v1/jobs", dict(SPEC, where="remote",
                                                   tree_id="custom-2"))
    assert first["state"] == second["state"] == "queued"
    http_call("POST", "/v1/hosts/custom/undrain")
    _, beat = http_call("POST", "/v1/hosts/custom/heartbeat", {"running": []},
                        hdr(token))
    assert beat["lease"] is None
    queued = manager.store.get_job(first["id"])
    assert queued["state"] == "pending_sync"
    assert queued["workspace"] == "/custom/ws/" + first["id"]
    assert manager.store.get_job(second["id"])["state"] == "queued"  # slot reserved
    assert http_call("POST", "/v1/jobs/%s/ready" % first["id"], {})[0] == 200
    _, beat = http_call("POST", "/v1/hosts/custom/heartbeat", {"running": []},
                        hdr(token))
    assert beat["lease"]["job"] == first["id"]
    assert beat["lease"]["workspace"] == "/custom/ws/" + first["id"]


def test_assign_queued_race_keeps_queued(http_call, manager, monkeypatch):
    _, added = http_call("POST", "/v1/hosts", {"name": "custom", "slots": 1,
                                               "labels": ["linux"]})
    token = added["token"]
    http_call("POST", "/v1/hosts/custom/heartbeat", {"running": []}, hdr(token))
    http_call("POST", "/v1/hosts/custom/drain")
    _, job = http_call("POST", "/v1/jobs", dict(SPEC, where="remote", tree_id="race"))
    http_call("POST", "/v1/hosts/custom/undrain")
    monkeypatch.setattr(manager.store, "assign_queued", lambda *a, **k: False)
    _, beat = http_call("POST", "/v1/hosts/custom/heartbeat", {"running": []},
                        hdr(token))
    assert beat["lease"] is None
    assert manager.store.get_job(job["id"])["state"] == "queued"


def test_reap_cas_and_failover_artifact_cleanup(manager, tmp_path, monkeypatch):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    manager.store.add_host("worker-c", ["linux"], 1, "t1", 1000, "/ws")
    manager.store.add_host("worker-a", ["linux"], 1, "t2", 1000, "/ws")
    manager.store.touch_host("worker-c", 1000)
    manager.store.touch_host("worker-a", 1000, protocol=2)
    base = {"id": "bld-cas", "repo": "r", "cmd": '["x"]', "image": "i",
            "needs": '["linux"]', "requested": "auto", "tree_id": "t",
            "caches": "[]", "state": "running", "host": "worker-c",
            "workspace": "/ws/bld-cas", "timeout_s": 60, "created": 1,
            "updated": 1, "lease_until": 1, "attempts": 0}
    manager.store.create_job(base)
    data = b"x" * 10
    path = manager._artifact_path("bld-cas")
    manager.store_artifact("bld-cas", base64.b64decode("H4sIAAAAAAAAAw=="), "worker-c")
    # A valid gzip artifact is not required for _remove_artifact; ensure the file exists.
    with open(path, "wb") as fh:
        fh.write(data)
    original = manager._requeue_lost_worker

    def racing(job, now):
        manager.store.update_job(job["id"], lease_until=1000)
        return original(job, now)

    monkeypatch.setattr(manager, "_requeue_lost_worker", racing)
    assert manager.reap(now=100) == []
    still = manager.store.get_job("bld-cas")
    assert still["state"] == "running" and still["lease_until"] == 1000
    assert os.path.exists(path)  # requeue defers stale artifact removal until the next lease

    monkeypatch.setattr(manager, "_requeue_lost_worker", original)
    manager.store.update_job("bld-cas", lease_until=1)
    changed = manager.reap(now=200)
    assert changed and changed[0]["state"] == "pending_sync"
    assert changed[0]["host"] == "worker-a"
    assert os.path.exists(path)
    manager.store.update_job("bld-cas", state="ready")
    lease = manager._lease(manager.store.get_host("worker-a"), 200)
    assert lease["generation"] == 2 and not os.path.exists(path)


def test_logs_omitted_from_list_and_metrics_are_gauges(manager, http_call):
    manager.store.add_host('bad"host', ["linux"], 1, "t1", 1000, "/ws")
    manager.store.create_job({"id": "bld-log", "repo": "r", "cmd": '["x"]',
                              "image": "i", "state": "done", "logs": "secret",
                              "created": 1, "updated": 2})
    _, listing = http_call("GET", "/v1/jobs")
    assert "logs" not in listing["jobs"][0]
    _, detail = http_call("GET", "/v1/jobs/bld-log")
    assert detail["logs"] == "secret"
    _, metrics = http_call("GET", "/v1/metrics")
    assert "# TYPE dispatch_cache_hits_total gauge" in metrics
    assert 'dispatch_hosts{host="bad\\"host",status="ready"} 1' in metrics


def test_local_artifact_non_object_body(http_call):
    code, _ = http_call("POST", "/v1/jobs/x/local-artifact", [])
    assert code == 400
