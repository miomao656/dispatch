import base64
import io
import json
import os
import sqlite3
import tarfile
import time
import urllib.error
import urllib.request

import pytest

SPEC = {"repo": "my-app", "cmd": ["pytest", "-q"], "image": "python:3.14-slim",
        "needs": ["linux"], "tree_id": "p0"}
JUNIT = b"""<testsuite name="unit" tests="2" failures="1">
  <testcase classname="A" name="ok"/>
  <testcase classname="A" name="bad"><failure/></testcase>
</testsuite>"""


def raw(base, method, path, data=None, headers=None):
    request = urllib.request.Request(base + path, data=data, method=method)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def artifact_bundle():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("junit.xml")
        info.size = len(JUNIT)
        archive.addfile(info, io.BytesIO(JUNIT))
        note = tarfile.TarInfo("notes.txt")
        note.size = 2
        archive.addfile(note, io.BytesIO(b"ok"))
    return buf.getvalue()


def hdr(token):
    return {"X-Dispatch-Host-Token": token}


def running_job(http_call, host, spec=None):
    _, job = http_call("POST", "/v1/jobs", spec or SPEC)
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host["token"]))
    assert beat["lease"]["job"] == job["id"]
    return job


def test_submit_validation_and_idempotency(http_call, host, manager):
    for bad in (
        {"artifacts": "junit.xml"}, {"artifacts": ["/abs"]},
        {"artifacts": ["../x"]}, {"artifacts": [1]},
        {"cpus": 0}, {"cpus": "x"}, {"memory_mb": 0}, {"memory_mb": "x"},
        {"idempotency_key": 123}, {"idempotency_key": "x" * 201},
    ):
        assert http_call("POST", "/v1/jobs", dict(SPEC, **bad))[0] == 400, bad

    first = dict(SPEC, idempotency_key=" key-1 ", artifacts=["junit.xml"],
                 cpus=1.5, memory_mb=512)
    code, job = http_call("POST", "/v1/jobs", first)
    assert code == 202 and job["state"] == "pending_sync"
    stored = manager.store.get_job(job["id"])
    assert stored["idempotency_key"] == "key-1" and stored["cpus"] == 1.5
    assert stored["memory_mb"] == 512
    code, same = http_call("POST", "/v1/jobs", dict(first, tree_id="other"))
    assert code == 202 and same["id"] == job["id"]

    existing = manager._create_job({"id": "bld-race", "repo": "r", "cmd": "[]",
                                    "image": "i", "idempotency_key": "key-1"})
    assert existing["id"] == job["id"]
    with pytest.raises(sqlite3.IntegrityError):
        manager._create_job({"id": job["id"], "repo": "r", "cmd": "[]", "image": "i"})

    # A cache hit still records the idempotency key and timestamps.
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    http_call("POST", "/v1/attempts/%s/finish" % job["id"],
              {"exit": 0, "duration": 1.0}, hdr(host["token"]))
    code, cached = http_call("POST", "/v1/jobs", dict(
        SPEC, idempotency_key="cached", cpus=1.5, memory_mb=512))
    assert code == 202 and cached["cache_hit"] is True
    assert cached["timings"]["finished_at"] is not None


def test_timing_metrics_and_lease_resources(http_call, host, manager):
    _, job = http_call("POST", "/v1/jobs", dict(SPEC, cpus=2.0, memory_mb=256,
                                               artifacts=["junit.xml"]))
    _, pending = http_call("GET", "/v1/jobs/" + job["id"])
    assert pending["timings"]["started_at"] is None
    assert pending["timings"]["wait_seconds"] >= 0
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host["token"]))
    lease = beat["lease"]
    assert lease["job"] == job["id"]
    assert lease["cpus"] == 2.0 and lease["memory_mb"] == 256
    assert lease["artifact_patterns"] == ["junit.xml"]
    http_call("POST", "/v1/attempts/%s/finish" % job["id"],
              {"exit": 0, "duration": 0.5}, hdr(host["token"]))
    _, finished = http_call("GET", "/v1/jobs/" + job["id"])
    timings = finished["timings"]
    assert timings["synced_at"] is not None and timings["started_at"] is not None
    assert timings["finished_at"] is not None
    assert timings["run_seconds"] == 0.5
    code, metrics = http_call("GET", "/v1/metrics")
    assert code == 200
    assert "dispatch_cache_hits_total" in metrics
    assert "dispatch_job_wait_seconds_sum" in metrics
    assert "dispatch_job_run_seconds_sum" in metrics
    assert "dispatch_artifact_bytes_total" in metrics


def test_artifact_upload_download_summary_and_cleanup(http_call, host, manager,
                                                     tmp_path):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    job = running_job(http_call, host)
    data = artifact_bundle()
    code, raw_body = raw(http_call.base, "POST",
                         "/v1/attempts/%s/artifact" % job["id"], data,
                         {"X-Dispatch-Host-Token": host["token"],
                          "Content-Type": "application/gzip"})
    assert code == 200
    uploaded = json.loads(raw_body)
    assert uploaded["artifact"]["files"] == ["junit.xml", "notes.txt"]
    assert uploaded["test_summary"]["tests"] == 2
    _, detail = http_call("GET", "/v1/jobs/" + job["id"])
    assert detail["artifacts"][0]["size"] == len(data)
    assert detail["test_summary"]["failed"] == ["A.bad"]
    code, downloaded = raw(http_call.base, "GET",
                           "/v1/jobs/%s/artifact" % job["id"])
    assert code == 200 and downloaded == data
    _, metrics = http_call("GET", "/v1/metrics")
    assert "dispatch_artifact_bytes_total %d" % len(data) in metrics

    http_call("POST", "/v1/attempts/%s/finish" % job["id"],
              {"exit": 0, "duration": 1.0}, hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    _, retried = http_call("GET", "/v1/jobs/" + job["id"])
    assert retried["artifacts"] == [] and retried["test_summary"] is None
    assert os.path.exists(manager._artifact_path(job["id"]))

    # Artifact files are removed with old terminal jobs.
    manager.store.update_job(job["id"], state="done", updated=1.0,
                             artifacts=json.dumps([{"size": 3}]))
    path = manager._artifact_path(job["id"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"old")
    manager.cfg["job_ttl"] = 10
    manager.reap(now=100)
    assert not os.path.exists(path) and manager.store.get_job(job["id"]) is None


def test_artifact_errors_and_missing_files(http_call, host, manager, tmp_path):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    job = running_job(http_call, host)
    body = artifact_bundle()
    assert raw(http_call.base, "POST", "/v1/attempts/%s/artifact" % job["id"],
               body)[0] == 401
    assert raw(http_call.base, "POST", "/v1/attempts/%s/artifact" % job["id"],
               b"", {"X-Dispatch-Host-Token": host["token"]})[0] == 400
    manager.cfg["max_artifact_bytes"] = 4
    assert raw(http_call.base, "POST", "/v1/attempts/%s/artifact" % job["id"],
               body, {"X-Dispatch-Host-Token": host["token"]})[0] == 413
    assert manager.store_artifact(job["id"], body, "worker-c")[1] == 413
    manager.cfg["max_artifact_bytes"] = 25 * 1024 * 1024

    _, other = http_call("POST", "/v1/hosts", {"name": "worker-a"})
    http_call("POST", "/v1/hosts/worker-a/heartbeat", {"running": []},
              {"X-Dispatch-Host-Token": other["token"]})
    assert raw(http_call.base, "POST", "/v1/attempts/%s/artifact" % job["id"],
               body, {"X-Dispatch-Host-Token": other["token"]})[0] == 404
    assert manager.store_artifact(job["id"], b"", "worker-c")[1] == 400
    assert manager.store_artifact("nope", body, "worker-c")[1] == 404
    assert manager.store_artifact(job["id"], body, "wrong")[1] == 404
    assert manager._artifact_path("../bad") is None
    assert manager.store_artifact("../bad", body, "worker-c")[1] == 404
    manager.store.create_job({"id": "../bad", "repo": "r", "cmd": "[]", "image": "i",
                              "state": "running", "host": "worker-c", "workspace": "/tmp"})
    assert manager.store_artifact("../bad", body, "worker-c")[1] == 400

    _, pending = http_call("POST", "/v1/jobs", dict(SPEC, host="worker-a", tree_id="pending"))
    assert raw(http_call.base, "POST", "/v1/attempts/%s/artifact" % pending["id"],
               body, {"X-Dispatch-Host-Token": other["token"]})[0] == 409

    assert raw(http_call.base, "GET", "/v1/jobs/nope/artifact")[0] == 404
    assert raw(http_call.base, "GET", "/v1/jobs/%s/artifact" % job["id"])[0] == 404
    # Upload then remove the file; a corrupt artifacts column also 404s.
    assert manager.store_artifact(job["id"], body, "worker-c")[1] == 200
    os.remove(manager._artifact_path(job["id"]))
    assert raw(http_call.base, "GET", "/v1/jobs/%s/artifact" % job["id"])[0] == 404
    manager.store.update_job(job["id"], artifacts="not json")
    assert raw(http_call.base, "GET", "/v1/jobs/%s/artifact" % job["id"])[0] == 404
    manager._remove_artifact("missing")


def test_cache_is_repo_scoped_and_artifacts_bypass_cache(http_call, manager):
    now = time.time()
    common = {"cmd": '["x"]', "image": "i", "needs": "[]", "tree_id": "same",
              "state": "done", "exit_code": 0, "updated": now, "duration": 1.0}
    manager.store.create_job(dict(common, id="other-job", repo="other", logs="other"))
    _, miss = http_call("POST", "/v1/jobs", {"repo": "alpha", "cmd": ["x"],
                                             "image": "i", "needs": [],
                                             "tree_id": "same"})
    assert miss["state"] == "local" and miss["cache_hit"] is False
    manager.store.create_job(dict(common, id="alpha-job", repo="alpha", logs="alpha"))
    _, hit = http_call("POST", "/v1/jobs", {"repo": "alpha", "cmd": ["x"],
                                            "image": "i", "needs": [],
                                            "tree_id": "same"})
    assert hit["cache_hit"] is True and hit["logs"] == "alpha"
    _, artifact_job = http_call("POST", "/v1/jobs", {
        "repo": "alpha", "cmd": ["x"], "image": "i", "needs": [],
        "tree_id": "same", "artifacts": ["junit.xml"]})
    assert artifact_job["cache_hit"] is False and artifact_job["state"] == "local"


def test_local_artifact_upload_and_validation(http_call, manager, tmp_path):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    _, local = http_call("POST", "/v1/jobs", {"repo": "app", "cmd": ["x"],
                                              "image": "none", "needs": ["darwin"]})
    assert local["state"] == "local"
    body = {"data": base64.b64encode(artifact_bundle()).decode()}
    code, uploaded = http_call("POST", "/v1/jobs/%s/local-artifact" % local["id"], body)
    assert code == 200 and uploaded["test_summary"]["tests"] == 2
    code, downloaded = raw(http_call.base, "GET", "/v1/jobs/%s/artifact" % local["id"])
    assert code == 200 and downloaded == artifact_bundle()
    assert http_call("POST", "/v1/jobs/%s/local-artifact" % local["id"],
                     {"data": "!!!"})[0] == 400
    assert http_call("POST", "/v1/jobs/%s/local-artifact" % local["id"],
                     {"data": 123})[0] == 400
    assert http_call("POST", "/v1/jobs/nope/local-artifact", body)[0] == 404
    assert manager.store_local_artifact("nope", artifact_bundle())[1] == 404
    manager.cfg["max_artifact_bytes"] = 4
    assert http_call("POST", "/v1/jobs/%s/local-artifact" % local["id"],
                     {"data": "A" * 5000})[0] == 413
    assert manager.store_local_artifact(local["id"], b"")[1] == 400
    manager.cfg["max_artifact_bytes"] = 25 * 1024 * 1024
    # A non-local job rejects local artifact uploads.
    _, added = http_call("POST", "/v1/hosts", {"name": "worker-c", "slots": 1,
                                               "labels": ["linux"]})
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
              {"X-Dispatch-Host-Token": added["token"]})
    _, pending = http_call("POST", "/v1/jobs", SPEC)
    assert manager.store_local_artifact(pending["id"], artifact_bundle())[1] == 409
    bad = raw(http_call.base, "POST", "/v1/jobs/%s/local-artifact" % local["id"],
              b"{bad", {"Content-Type": "application/json"})
    assert bad[0] == 400


def test_inflight_worker_failover(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "t1", 1000, "/ws")
    manager.store.add_host("worker-a", ["linux"], 1, "t2", 1000, "/ws")
    manager.store.touch_host("worker-c", 1000)
    manager.store.touch_host("worker-a", 1000, protocol=2)
    base = {"id": "bld-f", "repo": "r", "cmd": '["x"]', "image": "i",
            "needs": '["linux"]', "requested": "auto", "tree_id": "t",
            "caches": "[]", "state": "running", "host": "worker-c",
            "workspace": "/ws/bld-f", "timeout_s": 60, "created": 1,
            "updated": 1, "lease_until": 1, "attempts": 0}
    manager.store.create_job(base)
    changed = manager.reap(now=100)
    assert changed[0]["state"] == "pending_sync"
    assert changed[0]["host"] == "worker-a" and changed[0]["attempts"] == 1
    assert changed[0]["workspace"] == "/ws/bld-f"
    assert changed[0]["ssh_host"] == "worker-a"
    assert changed[0]["started_at"] is None and changed[0]["finished_at"] is None
    # Second loss is not retried again.
    manager.store.update_job("bld-f", state="running", host="worker-a", lease_until=1)
    changed = manager.reap(now=200)
    assert changed[0]["state"] == "failed" and changed[0]["attempts"] == 2
    assert "lost lease" in changed[0]["error"]


def test_inflight_failover_remote_no_replacement_and_local(manager):
    manager.store.add_host("worker-c", ["linux"], 1, "t1", 1000, "/ws")
    base = {"id": "bld-remote", "repo": "r", "cmd": '["x"]', "image": "i",
            "needs": '["linux"]', "requested": "remote", "tree_id": "t",
            "caches": "[]", "state": "running", "host": "worker-c",
            "workspace": "/ws/bld-remote", "timeout_s": 60, "created": 1,
            "updated": 1, "lease_until": 1, "attempts": 0}
    manager.store.create_job(base)
    changed = manager.reap(now=100)
    assert changed[0]["state"] == "failed"
    assert "no replacement" in changed[0]["error"]
    local = dict(base, id="bld-local", repo="local", requested="auto",
                 host="worker-c", lease_until=1)
    manager.store.create_job(local)
    changed = manager.reap(now=200)
    assert changed[0]["state"] == "local" and changed[0]["attempts"] == 1
    assert changed[0]["artifacts"] == "[]"


def test_retry_lease_removes_old_artifact_and_preserves_next_upload(http_call, host, manager,
                                                                     tmp_path):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    job = running_job(http_call, host)
    old = artifact_bundle()
    artifact_path = "/v1/attempts/%s/artifact" % job["id"]
    assert raw(http_call.base, "POST", artifact_path, old, hdr(host["token"]))[0] == 200
    http_call("POST", "/v1/attempts/%s/finish" % job["id"], {"exit": 0}, hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/retry" % job["id"], {})
    stored_path = manager._artifact_path(job["id"])
    assert os.path.exists(stored_path)
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2}, hdr(host["token"]))
    http_call("POST", "/v1/jobs/%s/ready" % job["id"], {})
    lease = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [], "protocol": 2},
                      hdr(host["token"]))[1]["lease"]
    assert lease["generation"] == 2 and not os.path.exists(stored_path)
    assert manager.store.get_job(job["id"])["artifacts"] == "[]"

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("new.txt")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"new"))
    new = buf.getvalue()
    assert raw(http_call.base, "POST", artifact_path + "?generation=2", new,
               hdr(host["token"]))[0] == 200
    with open(stored_path, "rb") as handle:
        assert handle.read() == new
    stored = manager.store.get_job(job["id"])
    assert json.loads(stored["artifacts"])[0]["files"] == ["new.txt"]
    http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": [job["id"]]},
              hdr(host["token"]))
    assert os.path.exists(stored_path)


def test_retry_artifact_cleanup_failure_blocks_lease(manager, tmp_path, monkeypatch):
    manager.cfg["artifact_root"] = str(tmp_path / "artifacts")
    manager.store.add_host("worker-c", ["linux"], 1, "token", 1000, "/ws")
    manager.store.touch_host("worker-c", time.time())
    manager.store.create_job({"id": "artifact-failure", "repo": "r", "cmd": "[]",
                              "image": "i", "state": "done", "created": 1, "updated": 1})
    assert manager.retry("artifact-failure")[1] == 200
    manager.store.update_job("artifact-failure", state="ready", host="worker-c",
                             workspace="/ws/artifact-failure")
    monkeypatch.setattr(manager, "_remove_artifact", lambda job_id: False)
    _, code, error = manager.heartbeat({"running": [], "protocol": 2}, "worker-c")
    assert code == 409 and "stale artifact" in error["error"]
    stored = manager.store.get_job("artifact-failure")
    assert stored["state"] == "ready" and stored["lease_until"] == 0
