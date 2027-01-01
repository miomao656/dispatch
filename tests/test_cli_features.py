import argparse
import json
import os
from types import SimpleNamespace

import pytest

from dispatch import cli, preflight, profile


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        reply = self.replies.pop(0)
        if callable(reply):
            return reply(method, path, body)
        return reply


def make_repo(tmp_path, plan=None, gradle="compileSdk = 37\ncompileSdkMinor = 1\n"):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    if gradle is not None:
        app = repo / "androidApp" / "app"
        app.mkdir(parents=True)
        (app / "build.gradle.kts").write_text(gradle)
        (repo / "androidApp" / "gradlew").write_text("")
    if plan is not None:
        (repo / ".dispatch").mkdir(exist_ok=True)
        (repo / ".dispatch" / "build.json").write_text(json.dumps(plan))
    return repo


def test_run_inherits_plan_and_cli_overrides(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path, {
        "schema": 2, "adapter": "gradle", "image": "plan-img", "workdir": "androidApp",
        "cmd": ["./gradlew", "test"], "install": ["echo plan-install"],
        "env": {"A": "1"}, "cache": [".gradle-user=plan-cache"],
        "needs": ["linux"], "where": "remote", "timeout_s": 123,
    })
    calls = []

    def fake_runner(client, repo_path, cmd, image, **kwargs):
        calls.append({"repo": repo_path, "cmd": cmd, "image": image, **kwargs})
        return {"id": "bld-1", "state": "done", "exit_code": 0, "cache_hit": False,
                "logs": "ok", "attempts": 0}, 202

    monkeypatch.setattr(cli, "_runner_call", fake_runner)
    assert cli.main(["run", "--repo", str(repo), "--", "pytest", "-q"],
                    client=lambda *a: (0, {})) == 0
    seen = calls[-1]
    assert seen["cmd"] == ["sh", "-c", "set -e; cd androidApp; exec pytest -q"]
    assert seen["image"] == "plan-img"
    assert seen["env"] == {"A": "1", "GRADLE_USER_HOME": "../.gradle-user"}
    assert seen["install"] == ["echo plan-install"]
    assert seen["caches"] == [{"path": ".gradle-user", "key": "plan-cache"}]
    assert seen["needs"] == ["linux"] and seen["where"] == "remote"
    assert seen["timeout"] == 123

    # Explicit overrides win; --install replaces the plan install list.
    assert cli.main(["run", "--repo", str(repo), "--image", "override-img",
                     "--install", "echo cli", "--", "echo", "hi"],
                    client=lambda *a: (0, {})) == 0
    seen = calls[-1]
    assert seen["cmd"] == ["sh", "-c", "set -e; cd androidApp; exec echo hi"]
    assert seen["image"] == "override-img" and seen["install"] == ["echo cli"]
    assert seen["env"] == {"A": "1", "GRADLE_USER_HOME": "../.gradle-user"}

    # With a plan, run needs no command or image flags at all.
    assert cli.main(["run", "--repo", str(repo)], client=lambda *a: (0, {})) == 0
    seen = calls[-1]
    assert seen["cmd"] == ["sh", "-c", "set -e; cd androidApp; exec ./gradlew test"]
    assert seen["image"] == "plan-img"


def test_run_without_plan_requires_cmd_and_image(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    args = SimpleNamespace(
        repo=str(empty), image=None, host=None, needs=None, where=None, timeout=None,
        cache=None, artifact=None, cmd=["echo", "hi"], idempotency_key=None,
        cpus=None, memory_mb=None, env=None, service=None, install=None)
    with pytest.raises(profile.ProfileError, match="no image"):
        cli.cmd_run(args, lambda *a: (0, {}))
    args.cmd = []
    with pytest.raises(profile.ProfileError, match="no .dispatch.toml"):
        cli.cmd_run(args, lambda *a: (0, {}))


def test_cmd_run_strips_leading_double_dash_and_uses_plan(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".dispatch").mkdir(parents=True)
    (repo / ".dispatch" / "build.json").write_text(json.dumps({
        "schema": 2, "image": "img", "cmd": ["echo", "plan"], "needs": ["linux"],
    }))
    seen = {}

    def fake_runner(client, repo_path, cmd, image, **kwargs):
        seen.update(cmd=cmd, image=image, **kwargs)
        return {"id": "bld-1", "state": "done", "exit_code": 0, "cache_hit": False,
                "logs": "", "attempts": 0}, 202

    args = SimpleNamespace(
        repo=str(repo), image=None, host=None, needs=None, where=None, timeout=None,
        cache=None, artifact=None, cmd=["--", "echo", "hi"], idempotency_key=None,
        cpus=None, memory_mb=None, env=None, service=None, install=None)
    assert cli.cmd_run(args, None, run_job_fn=fake_runner) == 0
    assert seen["cmd"] == ["echo", "hi"] and seen["image"] == "img"


def test_validate_cmd_override_and_plan_cmd(tmp_path):
    repo = make_repo(tmp_path, {
        "schema": 2, "image": "img", "cmd": ["echo", "plan"], "needs": ["linux"],
    })
    seen = []

    def run_job(client, repo_path, cmd, image, **kwargs):
        seen.append((cmd, image, kwargs))
        return {"id": "bld-1", "state": "queued"}, 202

    base = dict(repo=str(repo), image=None, where=None, host=None, timeout=None, wait=False)
    assert cli.cmd_validate(argparse.Namespace(cmd=["--", "echo", "override"], **base),
                            lambda *a: (0, {}), run_job_fn=run_job) == 0
    assert seen[-1][0] == ["echo", "override"]
    assert cli.cmd_validate(argparse.Namespace(cmd=["--"], **base),
                            lambda *a: (0, {}), run_job_fn=run_job) == 0
    assert seen[-1][0] == ["echo", "plan"]


def test_explain_includes_advice_and_preflight(tmp_path, capsys):
    repo = make_repo(tmp_path, {
        "schema": 2, "adapter": "gradle", "image": "dispatch-android-sdk:37",
        "workdir": "androidApp", "cmd": ["./gradlew", "test"],
    })
    hosts = [{
        "name": "thor", "status": "ready", "backend": "docker", "labels": ["linux"],
        "agent_version": "2.5.0", "features": ["docker", "install"],
        "images": [{"name": "dispatch-android-sdk:37", "id": "sha256:base",
                    "size_mb": 10, "created": 1, "derived": False}],
    }]
    client = FakeClient([(200, {"hosts": hosts})])
    assert cli.main(["explain", "--repo", str(repo)], client=client) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["cmd"] == ["sh", "-c", "set -e; cd androidApp; exec ./gradlew test"]
    assert output["advice"][0]["kind"] == "android_sdk"
    assert output["preflight"]["eligible"] is True
    assert output["preflight"]["hosts"][0]["base_image_id"] == "sha256:base"

    # A client error leaves the plan usable without preflight.
    def broken(method, path):
        raise OSError("offline")

    assert cli.cmd_explain(
        SimpleNamespace(repo=str(repo), image=None, where=None, host=None, timeout=None),
        broken) == 0
    output = json.loads(capsys.readouterr().out)
    assert "preflight" not in output and "advice" in output


def test_prepare_cases(tmp_path, capsys):
    repo = make_repo(tmp_path, {
        "schema": 2, "image": "img", "cmd": ["echo", "ok"], "needs": ["linux"],
    })
    args = SimpleNamespace(repo=str(repo))
    assert cli.cmd_prepare(args, lambda *a: (0, {})) == 0
    assert json.loads(capsys.readouterr().out)["prepared"] is False

    plan_repo = make_repo(tmp_path / "with-install", {
        "schema": 2, "image": "img", "cmd": ["echo", "ok"], "needs": ["linux"],
        "install": ["echo install"], "env": {"A": "1"},
    })
    seen = []

    def run_job(client, repo_path, cmd, image, **kwargs):
        seen.append((cmd, image, kwargs))
        return {"id": "bld-1", "state": "done", "exit_code": 0}, 202

    assert cli.cmd_prepare(SimpleNamespace(repo=str(plan_repo)),
                           lambda *a: (0, {}), run_job_fn=run_job) == 0
    assert seen[-1][0] == ["sh", "-c", "true"]
    assert seen[-1][2]["install"] == ["echo install"]
    assert seen[-1][2]["where"] == "remote"
    assert json.loads(capsys.readouterr().out)["prepared"] is True

    assert cli.cmd_prepare(SimpleNamespace(repo=str(plan_repo)), lambda *a: (0, {}),
                           run_job_fn=lambda *a, **k: ({"state": "failed", "exit_code": 1}, 202)) == 1
    assert json.loads(capsys.readouterr().out)["prepared"] is False
    assert cli.cmd_prepare(SimpleNamespace(repo=str(plan_repo)), lambda *a: (0, {}),
                           run_job_fn=lambda *a, **k: ({"error": "bad"}, 400)) == 1


def test_watch_streams_logs_states_hints_and_timeout(capsys):
    done = {"id": "bld-1", "state": "done", "exit_code": 0, "duration": 1.2,
            "logs": "line1\nline2\n", "failure": {"summary": "Build failed",
                                                   "hint": "check the log"}}
    client = FakeClient([
        (200, {"id": "bld-1", "state": "running", "logs": "line1\n"}),
        (200, {"id": "bld-1", "state": "queued", "logs": "line1\n"}),
        (200, done),
    ])
    args = SimpleNamespace(target="bld-1", timeout=None)
    assert cli.cmd_watch(args, client, clock=lambda: 0, sleep=lambda s: None) == 0
    captured = capsys.readouterr()
    assert captured.out == "line1\nline2\n"
    assert "[state=queued]" in captured.err
    assert "[done] exit=0 duration=1.2" in captured.err
    assert "[failure] Build failed — check the log" in captured.err

    failed = {"id": "bld-2", "state": "failed", "exit_code": 7, "duration": 1.0,
              "logs": "x"}
    assert cli.cmd_watch(args, FakeClient([(200, failed)]), clock=lambda: 0,
                         sleep=lambda s: None) == 7
    assert "[failed] exit=7 duration=1.0" in capsys.readouterr().err
    running_log = {"id": "bld-3", "state": "running", "logs": "abcdef"}
    cancelled = {"id": "bld-3", "state": "cancelled", "exit_code": None, "logs": "x"}
    assert cli.cmd_watch(args, FakeClient([(200, running_log), (200, cancelled)]),
                         clock=lambda: 0, sleep=lambda s: None) == 1
    assert capsys.readouterr().out == "abcdefx"
    assert cli.cmd_watch(args, FakeClient([(404, {"error": "missing"})]), clock=lambda: 0,
                         sleep=lambda s: None) == 1
    assert "missing" in capsys.readouterr().err

    now = {"t": 0.0}
    ticks = []

    def tick(seconds):
        ticks.append(seconds)
        now["t"] += seconds

    running = {"id": "bld-4", "state": "running", "logs": ""}
    assert cli.cmd_watch(args, FakeClient([(200, running)] * 4), clock=lambda: now["t"],
                         sleep=tick, interval=0.5, max_wait=1.0) == 124
    assert "timed out" in capsys.readouterr().err and ticks == [0.5, 0.5]


def test_retry_fix_install_and_no_repo_path(capsys):
    failed_job = {"id": "bld-1", "state": "failed",
                  "failure": {"summary": "Missing SDK", "hint": "fix",
                              "install": ["echo fix"]}}
    client = FakeClient([
        (200, failed_job),
        (200, {"id": "bld-1", "state": "queued"}),
    ])
    args = SimpleNamespace(target="bld-1", install=["echo extra"], fix=True,
                           no_sync=False, wait=False)
    assert cli.cmd_retry(args, client, clock=lambda: 0, sleep=lambda s: None) == 0
    assert client.calls[0] == ("GET", "/v1/jobs/bld-1", None)
    assert client.calls[1] == ("POST", "/v1/jobs/bld-1/retry",
                               {"install": ["echo extra", "echo fix"]})
    assert json.loads(capsys.readouterr().out)["id"] == "bld-1"

    # --fix with no usable hint fails clearly.
    no_fix = FakeClient([(200, {"id": "bld-2", "state": "failed", "failure": {}})])
    assert cli.cmd_retry(SimpleNamespace(target="bld-2", install=None, fix=True,
                                         no_sync=False, wait=False),
                         no_fix) == 2
    assert "no automatic fix" in capsys.readouterr().err
    # --fix GET failure.
    assert cli.cmd_retry(SimpleNamespace(target="bld-3", install=None, fix=True,
                                         no_sync=False, wait=False),
                         FakeClient([(404, {"error": "missing"})])) == 1
    capsys.readouterr()
    # Plain --install without --fix only POSTs.
    plain = FakeClient([(200, {"id": "bld-4", "state": "queued"})])
    assert cli.cmd_retry(SimpleNamespace(target="bld-4", install=["echo x"], fix=False,
                                         no_sync=False, wait=False),
                         plain, clock=lambda: 0, sleep=lambda s: None) == 0
    assert plain.calls == [("POST", "/v1/jobs/bld-4/retry", {"install": ["echo x"]})]
    assert "dispatch sync-agent" in capsys.readouterr().err
    # Retry errors and the queued-with-no-local-checkout hint.
    assert cli.cmd_retry(SimpleNamespace(target="bld-5", install=None, fix=False,
                                         no_sync=False, wait=False),
                         FakeClient([(409, {"error": "busy"})])) == 1
    assert "busy" in capsys.readouterr().err
    queued = FakeClient([(200, {"id": "bld-6", "state": "queued",
                                "repo_path": "/does/not/exist"})])
    assert cli.cmd_retry(SimpleNamespace(target="bld-6", install=None, fix=False,
                                         no_sync=False, wait=False),
                         queued, clock=lambda: 0, sleep=lambda s: None) == 0
    assert "dispatch sync-agent" in capsys.readouterr().err
    capsys.readouterr()


def test_retry_syncs_local_checkout_and_waits(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    job = {"id": "bld-1", "state": "queued", "repo_path": str(repo)}
    pending = {"id": "bld-1", "state": "pending_sync", "repo_path": str(repo),
               "ssh_host": "user@worker", "host": "worker", "workspace": "/ws/bld-1"}
    ready = {"id": "bld-1", "state": "ready", "repo_path": str(repo)}
    client = FakeClient([
        (200, job),
        (200, pending),
        (200, pending),
        (200, ready),
    ])
    synced = []

    def sync(src, host, workspace):
        synced.append((src, host, workspace))

    step = {"n": 0}

    def sleep(seconds):
        step["n"] += 1

    args = SimpleNamespace(target="bld-1", install=["echo install"], fix=False,
                           no_sync=False, wait=False)
    assert cli.cmd_retry(args, client, sync=sync, clock=lambda: step["n"],
                         sleep=sleep, sync_wait=5) == 0
    assert synced == [(os.path.realpath(repo), "user@worker", "/ws/bld-1")]
    assert client.calls[-1] == ("POST", "/v1/jobs/bld-1/ready", {"workspace": "/ws/bld-1"})
    assert json.loads(capsys.readouterr().out)["state"] == "ready"

    # Poll error after retry.
    bad = FakeClient([(200, job), (500, {"error": "gone"})])
    assert cli.cmd_retry(args, bad, sync=sync, clock=lambda: 0, sleep=sleep) == 1
    assert "gone" in capsys.readouterr().err
    # Sync error.
    bad_sync = FakeClient([(200, job), (200, pending), (200, pending)])
    assert cli.cmd_retry(args, bad_sync, sync=lambda *a: (_ for _ in ()).throw(OSError("ssh")),
                         clock=lambda: 0, sleep=sleep) == 1
    assert "sync failed: ssh" in capsys.readouterr().err
    # --wait returns the final job state/exit code.
    wait_calls = []

    def wait_fn(client_, job_id, timeout):
        wait_calls.append((job_id, timeout))
        return {"id": job_id, "state": "done", "exit_code": 0}

    assert cli.cmd_retry(SimpleNamespace(target="bld-1", install=None, fix=False,
                                         no_sync=True, wait=True),
                         FakeClient([(200, {"id": "bld-1", "state": "queued"})]),
                         wait_fn=wait_fn, clock=lambda: 0, sleep=sleep) == 0
    assert wait_calls == [("bld-1", 3600)]
    assert cli.cmd_retry(SimpleNamespace(target="bld-1", install=None, fix=False,
                                         no_sync=True, wait=True),
                         FakeClient([(200, {"id": "bld-1", "state": "queued"})]),
                         wait_fn=lambda *a: {"id": "bld-1", "state": "failed", "exit_code": 5},
                         clock=lambda: 0, sleep=sleep) == 5
    assert cli.cmd_retry(SimpleNamespace(target="bld-1", install=None, fix=False,
                                         no_sync=True, wait=True),
                         FakeClient([(200, {"id": "bld-1", "state": "queued"})]),
                         wait_fn=lambda *a: {"id": "bld-1", "state": "running"},
                         clock=lambda: 0, sleep=sleep) == 1


def test_sync_agent_paths(tmp_path, capsys):
    root = tmp_path / "root"
    inside = root / "repo-a"
    inside.mkdir(parents=True)
    failing = root / "repo-b"
    failing.mkdir()
    ready_fail = root / "repo-c"
    ready_fail.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    jobs = [
        {"id": "bld-1", "repo_path": str(inside), "ssh_host": "worker", "workspace": "/ws/1"},
        {"id": "bld-missing-path", "repo_path": str(tmp_path / "nope"), "host": "worker",
         "workspace": "/ws/m"},
        {"id": "bld-outside", "repo_path": str(outside), "host": "worker",
         "workspace": "/ws/o"},
        {"id": "bld-no-workspace", "repo_path": str(inside)},
        {"id": "bld-fail-sync", "repo_path": str(failing), "host": "worker",
         "workspace": "/ws/f"},
        {"id": "bld-fail-ready", "repo_path": str(ready_fail), "host": "worker",
         "workspace": "/ws/r"},
        "not-a-dict",
    ]

    def http(method, path, body=None):
        if method == "GET" and path == "/v1/jobs?state=pending_sync":
            return 200, {"jobs": jobs}
        if method == "GET" and path.startswith("/v1/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            for job in jobs:
                if isinstance(job, dict) and job.get("id") == job_id:
                    return 200, dict(job, state="pending_sync")
            return 404, {"error": "unknown job"}
        if path.endswith("/bld-1/ready"):
            assert body == {"workspace": "/ws/1"}
            return 200, {"id": "bld-1", "state": "ready"}
        if path.endswith("/bld-fail-ready/ready"):
            return 500, {"error": "busy"}
        raise AssertionError((method, path, body))

    synced = []

    def sync(src, host, workspace):
        if src == os.path.realpath(failing):
            raise OSError("ssh down")
        synced.append((src, host, workspace))

    args = SimpleNamespace(root=[str(root)], interval=0.5, once=True)
    assert cli.cmd_sync_agent(args, http, sync=sync) == 0
    assert synced == [
        (os.path.realpath(inside), "worker", "/ws/1"),
        (os.path.realpath(ready_fail), "worker", "/ws/r"),
    ]
    err = capsys.readouterr().err
    assert "bld-fail-sync: ssh down" in err and "bld-fail-ready: ready failed: busy" in err

    # Loop mode without jobs; also tolerates non-dict / error responses.
    sleeps = []
    replies = iter([(500, "down"), (200, {"jobs": [1]})])
    assert cli.cmd_sync_agent(
        SimpleNamespace(root=[], interval=0.5, once=False),
        lambda method, path, body=None: next(replies), sleep=sleeps.append,
        max_cycles=2) == 0
    assert sleeps == [0.5]
    assert cli.cmd_sync_agent(
        SimpleNamespace(root=[], interval=0.5, once=True),
        lambda method, path, body=None: (200, {"jobs": {}})) == 0

    # Failure backoff skips retries inside the 30 s window.
    calls = []
    replies = iter([(200, {"jobs": [jobs[4]]}),
                    (200, dict(jobs[4], state="pending_sync")),
                    (200, {"jobs": [jobs[4]]})])
    assert cli.cmd_sync_agent(
        SimpleNamespace(root=[], interval=1.0, once=False),
        lambda method, path, body=None: next(replies),
        sync=lambda *a: calls.append(a) or (_ for _ in ()).throw(OSError("down")),
        clock=lambda: 100.0, sleep=lambda s: None, max_cycles=2) == 0
    assert len(calls) == 1


def test_retry_skips_sync_when_job_left_pending_and_reports_refresh_error(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    pending = {"id": "bld-1", "state": "pending_sync", "repo_path": str(repo),
               "host": "worker", "workspace": "/ws/bld-1"}
    ready = dict(pending, state="ready")
    args = SimpleNamespace(target="bld-1", install=None, fix=False, no_sync=False, wait=False)
    synced = []
    client = FakeClient([(200, pending), (200, ready)])
    assert cli.cmd_retry(args, client, sync=lambda *a: synced.append(a),
                         clock=lambda: 0, sleep=lambda s: None) == 0
    assert synced == []
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    bad = FakeClient([(200, pending), (500, {"error": "gone"})])
    assert cli.cmd_retry(args, bad, sync=lambda *a: synced.append(a),
                         clock=lambda: 0, sleep=lambda s: None) == 1
    assert synced == [] and "gone" in capsys.readouterr().err


def test_sync_agent_skips_job_that_left_pending_and_reports_refresh_error(tmp_path, capsys):
    root = tmp_path / "root"
    repo = root / "repo"
    repo.mkdir(parents=True)
    jobs = [
        {"id": "bld-gone", "state": "pending_sync", "repo_path": str(repo),
         "host": "worker", "workspace": "/ws/g"},
        {"id": "bld-ready", "state": "pending_sync", "repo_path": str(repo),
         "host": "worker", "workspace": "/ws/r"},
    ]

    def http(method, path, body=None):
        if path == "/v1/jobs?state=pending_sync":
            return 200, {"jobs": jobs}
        if path == "/v1/jobs/bld-gone":
            return 500, {"error": "gone"}
        if path == "/v1/jobs/bld-ready":
            return 200, {"id": "bld-ready", "state": "ready"}
        raise AssertionError((method, path, body))

    synced = []
    assert cli.cmd_sync_agent(
        SimpleNamespace(root=[str(root)], interval=0.5, once=True),
        http, sync=lambda *a: synced.append(a)) == 0
    assert synced == []
    assert "bld-gone: job refresh failed: gone" in capsys.readouterr().err


def test_init_command_and_main_dispatch(tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.cmd_init(SimpleNamespace(repo=str(empty), force=False, print_only=False)) == 1
    assert "could not detect" in capsys.readouterr().err

    repo = make_repo(tmp_path)
    assert cli.main(["init", "--repo", str(repo), "--print"], client=lambda *a: (0, {})) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["image"] == "dispatch-android-sdk:37"
    assert not (repo / ".dispatch" / "build.json").exists()

    assert cli.cmd_init(SimpleNamespace(repo=str(repo), force=False, print_only=False)) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["wrote"].endswith(".dispatch/build.json")
    saved = json.loads((repo / ".dispatch" / "build.json").read_text())
    assert saved["android_sdk"] == ["platforms;android-37.1"]
    assert cli.cmd_init(SimpleNamespace(repo=str(repo), force=False, print_only=False)) == 1
    assert "already exists" in capsys.readouterr().err
    assert cli.cmd_init(SimpleNamespace(repo=str(repo), force=True, print_only=True)) == 0
    assert json.loads(capsys.readouterr().out)["adapter"] == "gradle"


def test_images_command_host_inventory(capsys):
    hosts = [{
        "name": "thor", "agent_version": "2.5.0", "features": ["docker", "install"],
        "disk_free_mb": 2048, "cache_used_mb": 512,
        "images": [{"name": "dispatch-deps:x", "derived": True, "size_mb": 10}],
    }, {"status": "ready"}, "not-a-host"]
    client = FakeClient([(200, {"hosts": hosts}), (200, {"hosts": hosts}),
                         (200, {"hosts": hosts})])
    assert cli.main(["images"], client=client) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["images"]["cargo"] == "engine-ci:1.100.1"
    assert payload["hosts"]["thor"]["agent_version"] == "2.5.0"
    assert payload["hosts"]["thor"]["images"][0]["derived"] is True
    assert cli.main(["images", "--host", "thor"], client=client) == 0
    assert "thor" in json.loads(capsys.readouterr().out)["hosts"]
    assert cli.main(["images", "--host", "missing"], client=client) == 1
    assert "unknown host" in capsys.readouterr().err
    # Without a reachable hub the built-in defaults still print.
    assert cli.main(["images"], client=lambda *a: (0, {})) == 0
    assert "hosts" in json.loads(capsys.readouterr().out)


def test_main_dispatches_doctor_fix_watch_prepare_and_sync(monkeypatch, capsys):
    seen = {}

    def fake_doctor(http, fix=False, **kwargs):
        seen["doctor_fix"] = fix
        return 0

    def fake_watch(args, client, **kwargs):
        seen["watch"] = args.target
        return 0

    def fake_prepare(args, client, **kwargs):
        seen["prepare"] = args.repo
        return 0

    def fake_sync(args, client, **kwargs):
        seen["sync"] = args.once
        return 0

    monkeypatch.setattr(cli, "cmd_doctor", fake_doctor)
    monkeypatch.setattr(cli, "cmd_watch", fake_watch)
    monkeypatch.setattr(cli, "cmd_prepare", fake_prepare)
    monkeypatch.setattr(cli, "cmd_sync_agent", fake_sync)
    client = lambda *a: (0, {})
    assert cli.main(["doctor", "--fix"], client=client) == 0
    assert cli.main(["watch", "bld-1"], client=client) == 0
    assert cli.main(["logs", "bld-2", "--follow"], client=client) == 0
    assert cli.main(["prepare", "--repo", "/r"], client=client) == 0
    assert cli.main(["sync-agent", "--once"], client=client) == 0
    assert seen == {"doctor_fix": True, "watch": "bld-2", "prepare": "/r", "sync": True}
