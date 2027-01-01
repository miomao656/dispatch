import pytest

from dispatch import runner


def test_run_job_calls_submitted_callback():
    seen = []

    def http(method, path, body=None):
        return 202, {"id": "bld-1", "state": "done", "exit_code": 0}

    job, status = runner.run_job(http, "/tmp/r", ["x"], "img", tree=lambda repo: "t",
                                 on_submitted=seen.append)
    assert status == 202 and job["id"] == "bld-1"
    assert seen == [{"id": "bld-1", "state": "done", "exit_code": 0}]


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
    state = {"value": "pending_sync"}

    def http(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST" and path == "/v1/jobs":
            return 202, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                         "workspace": "/w"}
        if method == "POST" and path == "/v1/jobs/bld-1/ready":
            state["value"] = "ready"
            return 202, {"state": "ready"}
        if method == "GET" and path == "/v1/jobs/bld-1":
            return 200, {"id": "bld-1", "state": state["value"], "host": "worker-c",
                         "workspace": "/w"}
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


def test_run_job_includes_only_nonempty_env_and_services():
    calls = []

    def http(method, path, body=None):
        calls.append(body)
        return 202, {"id": "bld-1", "state": "done", "exit_code": 0}

    services = [{"name": "db", "image": "postgres:18", "ready": "pg_isready"}]
    runner.run_job(http, "/tmp/r", ["x"], "img", tree=lambda repo: "t",
                   env={"A": "1"}, services=services,
                   install=["apt-get update"])
    assert calls[0]["env"] == {"A": "1"} and calls[0]["services"] == services
    assert calls[0]["install"] == ["apt-get update"]
    runner.run_job(http, "/tmp/r", ["x"], "img", tree=lambda repo: "t",
                   env={}, services=[], install=[])
    assert "env" not in calls[1] and "services" not in calls[1]
    assert "install" not in calls[1]


def test_local_shell_merges_env(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    runner._local_shell(["echo", "hi"], str(tmp_path), env={"A": "1"})
    assert seen["env"]["A"] == "1"


def test_local_services_fail_clearly():
    calls = []

    def http(method, path, body=None):
        calls.append((method, path, body))
        if path == "/v1/jobs/bld-1":
            return 200, {"id": "bld-1", "state": "failed", "exit_code": 125}
        return 202, {"id": "bld-1", "state": "local"}

    job, status = runner.run_job(
        http, "/tmp/r", ["x"], "img", tree=lambda repo: "t",
        services=[{"name": "db", "image": "postgres:18", "ready": "pg_isready"}])
    assert status == 202 and job["exit_code"] == 125
    result = next(body for method, path, body in calls if path.endswith("/local-result"))
    assert result["exit"] == 125 and "services require the docker backend" in result["logs"]


def test_local_install_fails_clearly():
    calls = []

    def http(method, path, body=None):
        calls.append((method, path, body))
        if path == "/v1/jobs/bld-1":
            return 200, {"id": "bld-1", "state": "failed", "exit_code": 125}
        return 202, {"id": "bld-1", "state": "local"}

    job, status = runner.run_job(
        http, "/tmp/r", ["x"], "img", tree=lambda repo: "t",
        install=["apt-get update"])
    assert status == 202 and job["exit_code"] == 125
    result = next(body for method, path, body in calls if path.endswith("/local-result"))
    assert result["exit"] == 125 and "install requires the docker backend" in result["logs"]


def test_local_job_forwards_env(monkeypatch):
    seen = {}

    def http(method, path, body=None):
        if method == "POST" and path == "/v1/jobs":
            return 202, {"id": "bld-1", "state": "local"}
        if path.endswith("/local-result"):
            return 202, {}
        return 200, {"id": "bld-1", "state": "done", "exit_code": 0}

    def local_shell(cmd, cwd, timeout=None, env=None):
        seen["env"] = env
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(runner, "_local_shell", local_shell)
    monkeypatch.setattr(runner, "_acquire_local_slot", lambda timeout: object())
    monkeypatch.setattr(runner, "_release_local_slot", lambda handle: None)
    job, status = runner.run_job(http, "/tmp/r", ["x"], "img", tree=lambda repo: "t",
                                 env={"A": "one"})
    assert status == 202 and job["state"] == "done" and seen["env"] == {"A": "one"}


def test_custom_local_runner_rejects_env_instead_of_dropping_it():
    calls, invoked = [], []

    def http(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST" and path == "/v1/jobs":
            return 202, {"id": "bld-1", "state": "local"}
        if path.endswith("/local-result"):
            return 202, {}
        return 200, {"id": "bld-1", "state": "failed", "exit_code": 125}

    def local_runner(cmd, repo):
        invoked.append((cmd, repo))
        return type("Result", (), {"returncode": 0})()

    job, status = runner.run_job(http, "/tmp/r", ["x"], "img", tree=lambda repo: "t",
                                 env={"A": "one"}, local_runner=local_runner)
    assert status == 202 and job["exit_code"] == 125 and not invoked
    result = next(body for method, path, body in calls if path.endswith("/local-result"))
    assert "custom local_runner does not support env" in result["logs"]
