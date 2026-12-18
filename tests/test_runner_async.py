import pytest

from dispatch import runner


def test_blocking_false_returns_immediately_for_running_job():
    calls = []

    def http(method, path, body=None):
        calls.append((method, path, body))
        return 202, {"id": "bld-1", "state": "running", "host": "worker-c"}

    job, status = runner.run_job(http, "/tmp/r", ["x"], "img", blocking=False)
    assert status == 202 and job["_placement"] == "worker-c"
    assert calls == [("POST", "/v1/jobs", calls[0][2])]


@pytest.mark.parametrize(("system", "expected"),
                         [("Darwin", "macos"), ("Linux", "linux"), ("Windows", "windows"),
                          ("FreeBSD", "freebsd"), ("", "unknown")])
def test_client_platform_mapping(monkeypatch, system, expected):
    monkeypatch.setattr(runner.platform, "system", lambda: system)
    assert runner._client_platform() == expected


def test_blocking_false_syncs_pending_job_then_returns_ready():
    calls = []
    synced = []

    def http(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST" and path == "/v1/jobs":
            return 202, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                         "workspace": "/w"}
        if method == "POST" and path == "/v1/jobs/bld-1/ready":
            return 202, {"state": "ready"}
        if method == "GET" and path == "/v1/jobs/bld-1":
            return 200, {"id": "bld-1", "state": "ready", "host": "worker-c"}
        raise AssertionError((method, path))

    job, status = runner.run_job(
        http, "/tmp/r", ["x"], "img", blocking=False,
        sync=lambda repo, host, workspace: synced.append((repo, host, workspace)))
    assert status == 202 and job["state"] == "ready" and job["_placement"] == "worker-c"
    assert synced == [("/tmp/r", "worker-c", "/w")]
    assert ("POST", "/v1/jobs/bld-1/ready", {"workspace": "/w"}) in calls


def test_blocking_false_local_job_still_executes_locally():
    calls = []

    def http(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST" and path == "/v1/jobs":
            return 202, {"id": "bld-1", "state": "local"}
        if method == "POST" and path == "/v1/jobs/bld-1/local-result":
            return 202, {"state": "done"}
        if method == "GET" and path == "/v1/jobs/bld-1":
            return 200, {"id": "bld-1", "state": "done", "exit_code": 0, "host": "local"}
        raise AssertionError((method, path))

    job, status = runner.run_job(
        http, "/tmp/r", ["x"], "img", blocking=False,
        local_runner=lambda cmd, repo: type("P", (), {"returncode": 0})())
    assert status == 202 and job["state"] == "done" and job["_placement"] == "local"
