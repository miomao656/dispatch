import os
import io
import json
import tarfile
import threading
import time
from types import SimpleNamespace

import pytest

from dispatch import agent as agent_mod


def lease(workspace):
    return {"job": "bld-1", "cmd": ["python", "-m", "pytest"], "image": "python:3.14-slim",
            "workspace": workspace, "caches": [{"path": "target", "key": "rust"}]}


def test_sweep_workspaces_removes_only_old(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    old = root / "old"
    old.mkdir()
    os.utime(old, (1, 1))
    fresh = root / "fresh"
    fresh.mkdir()
    removed = agent_mod.sweep_workspaces(str(root), ttl_s=60, now=1000)
    assert removed == [str(old)]
    assert not old.exists() and fresh.exists()
    assert agent_mod.sweep_workspaces(str(tmp_path / "missing"), 60) == []


def test_prune_caches_lru(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    old = root / "old"
    old.mkdir()
    (old / "blob").write_bytes(b"x" * 3000)
    os.utime(old, (1, 1))
    new = root / "new"
    new.mkdir()
    (new / "blob").write_bytes(b"x" * 3000)
    os.utime(new, (2, 2))
    removed = agent_mod.prune_caches(str(root), max_mb=0.004)  # 4194 B budget
    assert removed == [str(old)]
    assert new.exists()
    assert agent_mod.prune_caches(str(tmp_path / "missing"), 1) == []


def test_docker_cmd_is_hardened_and_mounts_caches(tmp_path):
    workspace = tmp_path / "bld-1"
    cmd = agent_mod.docker_cmd(lease(str(workspace)), uid=1000,
                               cache_root=str(tmp_path / "cache"))
    assert cmd[:2] == ["docker", "run"]
    assert cmd[cmd.index("--name") + 1] == "dispatch-bld-1"
    assert "--rm" in cmd and "--init" in cmd
    assert "dispatch.managed=1" in cmd
    assert "dispatch.job=bld-1" in cmd
    assert cmd[cmd.index("--label") + 1] == "dispatch.managed=1"
    assert "1000:1000" in cmd
    assert "--cap-drop" in cmd and "no-new-privileges" in cmd
    assert any(arg.endswith(":/w/target") for arg in cmd)
    assert cmd[cmd.index("python:3.14-slim") + 1:][-1] == "python -m pytest"
    assert (workspace / "target").is_dir()
    assert (tmp_path / "cache" / "rust").is_dir()


def test_docker_cmd_resource_limits(tmp_path):
    lease_data = dict(lease(str(tmp_path / "bld-1")), cpus=1.5, memory_mb=256)
    cmd = agent_mod.docker_cmd(lease_data, uid=1000, cache_root=str(tmp_path / "cache"))
    assert cmd[cmd.index("--cpus") + 1] == "1.5"
    assert cmd[cmd.index("--memory") + 1] == "256M"
    assert cmd[cmd.index("--memory-swap") + 1] == "256M"


def test_docker_cmd_rejects_option_like_image(tmp_path):
    lease_data = dict(lease(str(tmp_path / "bld-1")), image="--privileged")
    with pytest.raises(ValueError):
        agent_mod.docker_cmd(lease_data, uid=1000, cache_root=str(tmp_path / "cache"))


def test_post_bytes_uses_host_token(monkeypatch):
    seen = {}

    class Response:
        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["data"] = request.data
        seen["host"] = request.headers.get("X-dispatch-host-token")
        return Response()

    monkeypatch.setattr(agent_mod.urllib.request, "urlopen", fake_urlopen)
    agent = agent_mod.Agent("worker-c", "http://srv", "tok")
    assert agent.post_bytes("/v1/attempts/bld-1/artifact", b"abc") == {"ok": True}
    assert seen == {"url": "http://srv/v1/attempts/bld-1/artifact", "data": b"abc",
                    "host": "tok"}


def test_attempt_post_headers_carry_generation(monkeypatch):
    seen = []

    class Response:
        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        headers = {key.lower(): value for key, value in request.header_items()}
        seen.append((request.full_url, headers.get("x-dispatch-generation")))
        return Response()

    monkeypatch.setattr(agent_mod.urllib.request, "urlopen", fake_urlopen)
    agent = agent_mod.Agent("worker-c", "http://srv", "tok")
    assert agent.post("/v1/attempts/bld-1/log", {"generation": 2, "chunk": "x"}) == {
        "ok": True}
    assert agent.post_bytes("/v1/attempts/bld-1/artifact?generation=3", b"abc") == {
        "ok": True}
    assert seen == [
        ("http://srv/v1/attempts/bld-1/log", "2"),
        ("http://srv/v1/attempts/bld-1/artifact?generation=3", "3")]


def test_execute_collects_artifacts_before_finish(tmp_path):
    posts, uploads = [], []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    agent.post_bytes = lambda path, data, timeout=120: uploads.append((path, data)) or {}
    workspace = tmp_path / "ws" / "bld-1"
    workspace.mkdir(parents=True)
    (workspace / "junit.xml").write_text("<testsuite tests='1'/>")
    lease_data = dict(lease(str(workspace)), artifact_patterns=["junit.xml"])
    assert agent.execute(lease_data) == 0
    assert uploads and uploads[0][0].split("?")[0].endswith("/attempts/bld-1/artifact")
    with tarfile.open(fileobj=io.BytesIO(uploads[0][1]), mode="r:gz") as archive:
        assert archive.getnames() == ["junit.xml"]
    assert posts[-1][0].endswith("/finish")
    assert not workspace.exists()


def test_attempt_requests_carry_lease_generation(tmp_path):
    posts, uploads = [], []
    workspace = tmp_path / "ws" / "bld-1"
    workspace.mkdir(parents=True)
    (workspace / "junit.xml").write_text("<testsuite tests='1'/>")
    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"),
        runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: (
            on_line("hello\n") or 0))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    agent.post_bytes = lambda path, data, timeout=120: uploads.append((path, data)) or {}
    data = dict(lease(str(workspace)), generation=1, artifact_patterns=["junit.xml"])
    assert agent.execute(data) == 0
    assert any(path.endswith("/log") and body["generation"] == 1
               for path, body in posts)
    assert posts[-1][0].endswith("/finish") and posts[-1][1]["generation"] == 1
    assert uploads[0][0].endswith("?generation=1")


def test_execute_artifact_failures_are_logged(tmp_path):
    posts, uploads = [], []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    agent.post_bytes = lambda path, data, timeout=120: uploads.append((path, data)) or {}
    workspace = tmp_path / "ws" / "bld-1"
    workspace.mkdir(parents=True)
    assert agent.execute(dict(lease(str(workspace)), artifact_patterns=["missing*"])) == 0
    assert uploads == []
    assert agent.execute(dict(lease(str(workspace)), artifact_patterns=["/abs"])) == 0
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "artifact upload failed" in logs


def test_execute_survives_transient_log_failure(tmp_path):
    calls = []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: (
                                on_line("hello\n") or 0),
                            sleep=lambda seconds: None)

    def post(path, body, timeout=40):
        calls.append((path, body))
        if path.endswith("/log"):
            raise OSError("log endpoint down")
        return {}

    agent.post = post
    assert agent.execute(lease(str(tmp_path / "ws"))) == 0
    assert sum(path.endswith("/log") for path, _ in calls) == 3
    assert any(path.endswith("/finish") for path, _ in calls)


def test_retry_helpers_raise_after_attempts(tmp_path):
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            sleep=lambda seconds: None)

    def fail(*args, **kwargs):
        raise OSError("down")

    agent.post = fail
    agent.post_bytes = fail
    with pytest.raises(OSError):
        agent._post_retry("/x", {})
    with pytest.raises(OSError):
        agent._post_bytes_retry("/x", b"data")


def test_execute_streams_chunks_and_reports_finish(tmp_path):
    posts = []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: (
                                [on_line("line %d\n" % i) for i in range(25)] and 0))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    assert agent.execute(lease(str(tmp_path / "ws"))) == 0
    log_chunks = [body["chunk"] for path, body in posts if path.endswith("/log")]
    assert "".join(log_chunks).count("line ") == 25
    assert len(log_chunks) == 2  # 20-line flush + tail
    assert posts[-1][0].endswith("/finish") and posts[-1][1]["exit"] == 0
    # Finished-job workspace is removed immediately; the persistent cache stays.
    assert not (tmp_path / "ws" / "bld-1").exists()
    assert (tmp_path / "cache" / "rust").is_dir()


def test_execute_reports_runner_exception(tmp_path):
    posts = []

    def runner(cmd, on_line, timeout=None, cancel_event=None):
        raise RuntimeError("docker missing")

    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"), runner=runner)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    assert agent.execute(lease(str(tmp_path / "ws"))) == 125
    assert "docker missing" in "".join(b["chunk"] for p, b in posts if p.endswith("/log"))
    assert not (tmp_path / "ws" / "bld-1").exists()


def test_execute_removes_workspace_before_reporting_finish(tmp_path):
    seen = {}
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0)

    def post(path, body, timeout=40):
        if path.endswith("/finish"):
            seen["workspace_exists_at_finish"] = (tmp_path / "ws" / "bld-1").exists()
        return {}

    agent.post = post
    assert agent.execute(lease(str(tmp_path / "ws"))) == 0
    assert seen["workspace_exists_at_finish"] is False


def test_heartbeat_starts_a_lease(monkeypatch):
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", slots=1, runner=lambda c, l, t=None: 0)
    started = []
    agent.post = lambda path, body, timeout=40: {
        "lease": {"job": "bld-9", "cmd": ["x"], "image": "i", "workspace": "/tmp/x", "caches": []}}
    monkeypatch.setattr(agent, "start", lambda lease: started.append(lease))
    assert agent.heartbeat_once()["job"] == "bld-9"
    assert started
    agent.post = lambda *a, **k: {"lease": None}
    assert agent.heartbeat_once() is None


def test_start_respects_slot_limit_and_runs():
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", slots=1, runner=lambda c, l, t=None: 0)
    executed = []
    agent.post = lambda *a, **k: {}
    agent.execute = lambda lease: executed.append(lease)
    agent.running = {"other"}
    agent.start({"job": "bld-2"})
    assert "bld-2" not in agent.running
    agent.running.clear()
    agent.start({"job": "bld-3"})
    for _ in range(100):
        if not agent.running:
            break
        time.sleep(0.01)
    assert executed and executed[0]["job"] == "bld-3"


def test_housekeep_sweeps_idle_workspaces_and_prunes_only_when_idle(tmp_path):
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    old = workspace_root / "old"
    old.mkdir()
    os.utime(old, (1, 1))
    active = workspace_root / "job"
    active.mkdir()
    os.utime(active, (1, 1))
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    killed = []
    images = []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", workspace_root=str(workspace_root),
                            cache_root=str(cache_root), workspace_ttl=0,
                            ps=lambda: ["dispatch-job", "dispatch-orphan"],
                            killer=killed.append, image_pruner=lambda: images.append(1) or True,
                            network_lister=lambda: [], network_remover=lambda name: None)
    agent.running = {"job"}
    busy = agent.housekeep(now=1000)
    assert busy["swept"] == [str(old)]
    assert active.exists()  # active job workspace is shielded
    assert busy["pruned"] == [] and busy["images"] is False
    assert busy["containers"] == ["dispatch-orphan"] and killed == ["dispatch-orphan"]
    agent.running.clear()
    idle = agent.housekeep(now=2000)
    assert idle["swept"] == [str(active)]
    assert idle["images"] is True and images == [1]
    # Image prune is throttled by image_prune_interval (default 3600 s).
    assert agent.housekeep(now=3000)["images"] is False
    assert agent.housekeep(now=6000)["images"] is True
    assert len(images) == 2


def test_run_forever_counts_beats_and_stops():
    beats = []
    sleeps = []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", heartbeat=1,
                            ps=lambda: [], image_pruner=lambda: True,
                            sleep=sleeps.append, network_lister=lambda: [],
                            network_remover=lambda name: None)
    agent.post = lambda *a, **k: beats.append(1) or {}
    assert agent.run_forever(max_heartbeats=2) == 2
    assert len(beats) == 2 and sleeps == [1]
    agent.stop()
    assert agent.run_forever() == 0


def test_safe_rel_path_rejects_traversal():
    assert agent_mod.safe_rel_path("target") == "target"
    assert agent_mod.safe_rel_path("/target/") == "target"
    for bad in ("", "..", "a/../b", "../etc"):
        try:
            agent_mod.safe_rel_path(bad)
        except ValueError:
            continue
        raise AssertionError("accepted %r" % bad)


def test_container_name_and_kill(monkeypatch):
    assert agent_mod._container_name(["docker", "run", "--name", "dispatch-x"]) == "dispatch-x"
    assert agent_mod._container_name(["docker", "run"]) is None
    calls = []
    monkeypatch.setattr(agent_mod.subprocess, "run", lambda *a, **k: calls.append(a) or None)
    agent_mod.docker_kill("dispatch-x")
    assert calls[0][0] == ["docker", "kill", "dispatch-x"]
    assert calls[1][0] == ["docker", "rm", "-f", "dispatch-x"]


def test_remove_workspace_is_confined_to_root(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    inside = root / "bld-1"
    inside.mkdir()
    (inside / "file").write_text("x")
    assert agent_mod.remove_workspace(str(root), str(inside)) is True
    assert not inside.exists()
    assert agent_mod.remove_workspace(str(root), str(inside)) is False
    outside = tmp_path / "outside"
    outside.mkdir()
    assert agent_mod.remove_workspace(str(root), str(outside)) is False
    assert outside.exists()
    link = root / "escape"
    os.symlink(str(outside), str(link))
    assert agent_mod.remove_workspace(str(root), str(link)) is False
    assert outside.exists()


def test_sweep_workspaces_respects_keep(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    for name in ("a", "b"):
        d = root / name
        d.mkdir()
        os.utime(d, (1, 1))
    removed = agent_mod.sweep_workspaces(str(root), ttl_s=60, now=1000, keep={"b"})
    assert removed == [str(root / "a")]
    assert (root / "b").exists()


def test_docker_ps_managed_and_prune_dangling(monkeypatch):
    def fake_run(out):
        def run(args, **kwargs):
            assert args[:2] == ["docker", "ps"] or args[:3] == ["docker", "image", "prune"]
            return out() if callable(out) else out
        return run

    ok = SimpleNamespace(returncode=0, stdout="dispatch-a\ndispatch-b\n\n")
    monkeypatch.setattr(agent_mod.subprocess, "run", fake_run(ok))
    assert agent_mod.docker_ps_managed() == ["dispatch-a", "dispatch-b"]
    monkeypatch.setattr(agent_mod.subprocess, "run",
                        fake_run(SimpleNamespace(returncode=1, stdout="")))
    assert agent_mod.docker_ps_managed() == []

    def boom(*a, **k):
        raise OSError("docker missing")

    monkeypatch.setattr(agent_mod.subprocess, "run", boom)
    assert agent_mod.docker_ps_managed() == []
    assert agent_mod.prune_dangling_images() is False
    monkeypatch.setattr(agent_mod.subprocess, "run",
                        fake_run(SimpleNamespace(returncode=0, stdout="")))
    assert agent_mod.prune_dangling_images() is True
    monkeypatch.setattr(agent_mod.subprocess, "run",
                        fake_run(SimpleNamespace(returncode=1, stdout="")))
    assert agent_mod.prune_dangling_images() is False


def test_sweep_containers_removes_orphans_and_keeps_active(monkeypatch):
    removed = []
    stale = agent_mod.sweep_containers(
        {"active"}, ps=lambda: ["dispatch-active", "dispatch-orphan"],
        remove=removed.append)
    assert stale == ["dispatch-orphan"] and removed == ["dispatch-orphan"]
    # Defaults are injectable seams (no real docker call here).
    monkeypatch.setattr(agent_mod, "docker_ps_managed", lambda: [])
    assert agent_mod.sweep_containers(set(), remove=lambda n: None) == []
    assert agent_mod.sweep_containers(set(), ps=lambda: []) == []


def test_docker_runner_stops_container_when_consumer_raises(monkeypatch):
    killed = []
    monkeypatch.setattr(agent_mod, "docker_kill", killed.append)

    class ExplodingStdout:
        def __iter__(self):
            return self

        def __next__(self):
            raise RuntimeError("pipe broke")

    class FakeProc:
        stdout = ExplodingStdout()
        killed = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    proc = FakeProc()
    monkeypatch.setattr(agent_mod.subprocess, "Popen", lambda *a, **k: proc)
    try:
        agent_mod._docker_runner(["docker", "run", "--name", "dispatch-x", "img"],
                                 lambda line: None, timeout=10)
    except RuntimeError as exc:
        assert "pipe broke" in str(exc)
    else:
        raise AssertionError("exception was swallowed")
    assert killed == ["dispatch-x"] and proc.killed is True


def test_docker_runner_kill_fallback_error_is_swallowed(monkeypatch):
    killed = []
    monkeypatch.setattr(agent_mod, "docker_kill", killed.append)

    class ExplodingStdout:
        def __iter__(self):
            return self

        def __next__(self):
            raise RuntimeError("pipe broke")

    class FakeProc:
        stdout = ExplodingStdout()

        def poll(self):
            return None

        def kill(self):
            raise OSError("already gone")

    monkeypatch.setattr(agent_mod.subprocess, "Popen", lambda *a, **k: FakeProc())
    try:
        agent_mod._docker_runner(["docker", "run", "--name", "dispatch-x", "img"],
                                 lambda line: None, timeout=10)
    except RuntimeError as exc:
        assert "pipe broke" in str(exc)
    else:
        raise AssertionError("exception was swallowed")
    assert killed == ["dispatch-x"]


def test_docker_runner_timeout_kills(monkeypatch):
    killed = []
    monkeypatch.setattr(agent_mod, "docker_kill", killed.append)

    class SlowStdout:
        def __iter__(self):
            return self

        def __next__(self):
            time.sleep(0.05)
            raise StopIteration

    class FakeProc:
        stdout = SlowStdout()

        def wait(self):
            return 0

    monkeypatch.setattr(agent_mod.subprocess, "Popen", lambda *a, **k: FakeProc())
    code = agent_mod._docker_runner(["docker", "run", "--name", "dispatch-x", "img"],
                                    lambda line: None, timeout=0.01)
    assert code == 124
    assert killed == ["dispatch-x"]


def test_execute_timeout_reports_124(tmp_path):
    killed = []

    def runner(cmd, on_line, timeout=None, cancel_event=None):
        raise TimeoutError()

    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "c"),
                            workspace_root=str(tmp_path / "w"), runner=runner,
                            killer=killed.append)
    agent.post = lambda *a, **k: {}
    lease = {"job": "bld-1", "cmd": ["sleep", "99"], "image": "img",
             "workspace": str(tmp_path / "w" / "bld-1"), "caches": [],
             "timeout_s": 1}
    assert agent.execute(lease) == 124
    assert killed == ["dispatch-bld-1"]


def test_native_cmd_symlinks_caches_and_replaces_files_and_dirs(tmp_path):
    workspace = tmp_path / "ws" / "bld-1"
    (workspace / "target").mkdir(parents=True)
    (workspace / "nested").mkdir()
    (workspace / "nested" / "cache").write_text("old")
    lease_data = {"job": "bld-1", "cmd": ["echo", "hi"], "workspace": str(workspace),
                  "caches": [{"path": "target", "key": "rust"},
                             {"path": "nested/cache", "key": "nested"}]}
    cmd = agent_mod.native_cmd(lease_data, str(tmp_path / "cache"))
    assert cmd == ["sh", "-c", "echo hi"]
    assert (workspace / "target").is_symlink()
    assert (workspace / "nested" / "cache").is_symlink()
    assert (tmp_path / "cache" / "rust").is_dir()
    # Symlink destinations and non-symlink files are replaced safely.
    agent_mod.native_cmd(lease_data, str(tmp_path / "cache"))
    (workspace / "nested" / "cache").unlink()
    (workspace / "nested" / "cache").write_text("file")
    agent_mod.native_cmd(lease_data, str(tmp_path / "cache"))
    assert (workspace / "nested" / "cache").is_symlink()


def test_native_agent_execute_streams_artifacts_and_cleans(tmp_path):
    posts = []
    bundles = []
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    agent.post_bytes = lambda path, data, timeout=120: bundles.append((path, data)) or {}
    lease_data = {"job": "bld-1", "cmd": ["sh", "-c", "echo native-ok; test -L target && echo cache-ok; echo artifact > result.txt"],
                  "workspace": str(tmp_path / "ws" / "bld-1"),
                  "caches": [{"path": "target", "key": "rust"}],
                  "artifact_patterns": ["result.txt"], "timeout_s": 10}
    assert agent.execute(lease_data) == 0
    logs = "".join(body["chunk"] for path, body in posts if path.endswith("/log"))
    assert "native-ok" in logs and "cache-ok" in logs
    assert posts[-1][0].endswith("/finish") and posts[-1][1]["exit"] == 0
    assert bundles and bundles[0][0].split("?")[0].endswith("/artifact")
    assert not (tmp_path / "ws" / "bld-1").exists()
    assert (tmp_path / "cache" / "rust").is_dir()


def test_native_agent_runner_exception_is_reported(tmp_path, monkeypatch):
    posts = []
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    monkeypatch.setattr(agent_mod, "_native_runner",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert agent.execute({"job": "bld-1", "cmd": ["true"], "workspace": str(tmp_path / "ws" / "bld-1"),
                          "caches": []}) == 125
    logs = "".join(body["chunk"] for path, body in posts if path.endswith("/log"))
    assert "boom" in logs
    assert not (tmp_path / "ws" / "bld-1").exists()


def test_native_agent_kill_and_housekeep(tmp_path, monkeypatch):
    killed = []
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            workspace_root=str(tmp_path / "ws"),
                            cache_root=str(tmp_path / "cache"), workspace_ttl=0)
    proc = object()
    agent._procs["bld-1"] = proc
    with agent._lock:
        agent.running.add("bld-1")
    monkeypatch.setattr(agent_mod, "_kill_process_group", killed.append)
    agent.kill("bld-1")
    assert killed == [proc]
    assert "bld-1" in agent.running
    agent.execute = lambda lease: None
    agent._run_and_forget({"job": "bld-1"})
    assert "bld-1" not in agent.running
    agent.kill("missing")
    got = agent.housekeep(now=1000)
    assert got == {"swept": [], "pruned": [], "containers": [], "images": False,
                   "deps_pruned": []}


def test_native_runner_success_timeout_and_consumer_exception(tmp_path):
    lines = []
    seen = []
    code = agent_mod._native_runner(["sh", "-c", "echo hi"], str(tmp_path),
                                    lines.append, timeout=10, on_proc=seen.append)
    assert code == 0 and lines == ["hi\n"] and len(seen) == 1
    assert agent_mod._native_runner(["sh", "-c", "sleep 5"], str(tmp_path),
                                    lines.append, timeout=0.05) == 124

    def explode(line):
        raise RuntimeError("pipe broke")

    with pytest.raises(RuntimeError):
        agent_mod._native_runner(["sh", "-c", "echo line; sleep 5"], str(tmp_path),
                                 explode, timeout=10)


def test_native_runner_merges_env(monkeypatch, tmp_path):
    seen = {}

    class Proc:
        stdout = iter(["ok\n"])

        def wait(self):
            return 0

    def popen(cmd, **kwargs):
        seen.update(kwargs)
        return Proc()

    monkeypatch.setattr(agent_mod.subprocess, "Popen", popen)
    lines = []
    assert agent_mod._native_runner(["echo", "ok"], str(tmp_path), lines.append,
                                    env={"A": "one"}) == 0
    assert seen["env"]["A"] == "one" and lines == ["ok\n"]


def test_agent_rejects_unknown_backend():
    with pytest.raises(ValueError):
        agent_mod.Agent("mac-worker", "http://srv", "tok", backend="nope")


def test_kill_process_group_falls_back_to_proc_kill(monkeypatch):
    killed = []

    class Proc:
        pid = 123

        def kill(self):
            killed.append(1)

    monkeypatch.setattr(agent_mod.os, "killpg", lambda *a: (_ for _ in ()).throw(OSError("gone")))
    agent_mod._kill_process_group(Proc())
    assert killed == [1]

    class BadProc(Proc):
        def kill(self):
            raise OSError("also gone")

    agent_mod._kill_process_group(BadProc())


def test_native_agent_forces_workspace_inside_root_and_flushes_logs(tmp_path, monkeypatch):
    posts = []
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}

    def fake_runner(cmd, cwd, on_line, timeout=None, on_proc=None):
        assert cwd == str(tmp_path / "ws" / "bld-1")
        for i in range(25):
            on_line("line %d\n" % i)
        return 0

    monkeypatch.setattr(agent_mod, "_native_runner", fake_runner)
    assert agent.execute({"job": "bld-1", "cmd": ["true"], "workspace": "/outside/escape",
                          "caches": []}) == 0
    chunks = [body["chunk"] for path, body in posts if path.endswith("/log")]
    assert len(chunks) == 2 and "".join(chunks).count("line ") == 25
    assert not (tmp_path / "ws" / "bld-1").exists()


def test_native_agent_artifact_failure_is_logged(tmp_path, monkeypatch):
    posts = []
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    monkeypatch.setattr(agent_mod, "collect_artifacts",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("upload broke")))
    assert agent.execute({"job": "bld-1", "cmd": ["sh", "-c", "echo hi; echo x > result.txt"],
                          "workspace": str(tmp_path / "ws" / "bld-1"), "caches": [],
                          "artifact_patterns": ["result.txt"]}) == 0
    logs = "".join(body["chunk"] for path, body in posts if path.endswith("/log"))
    assert "artifact upload failed: upload broke" in logs


def test_heartbeat_kills_cancelled_jobs():
    killed = []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", killer=killed.append)
    agent.running = {"bld-9"}
    agent.post = lambda *a, **k: {"cancel": ["bld-9"], "lease": None}
    agent.heartbeat_once()
    assert killed == ["dispatch-bld-9"] and agent.running == {"bld-9"}
    agent.execute = lambda lease: None
    agent._run_and_forget({"job": "bld-9"})
    assert not agent.running
    agent.kill("bld-8")
    assert killed[-1] == "dispatch-bld-8"


def test_docker_cmd_chowns_for_root_agent(tmp_path, monkeypatch):
    chowned = []
    monkeypatch.setattr(agent_mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(agent_mod.os, "chown", lambda path, uid, gid: chowned.append((path, uid)))
    agent_mod.docker_cmd({"job": "bld-1", "cmd": ["x"], "image": "i",
                          "workspace": str(tmp_path / "ws"), "caches": []},
                         uid=1000, cache_root=str(tmp_path / "cache"))
    assert any(uid == 1000 for _, uid in chowned)


def test_heartbeat_advertises_workspace_root():
    sent = {}
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", workspace_root="/srv/dispatch/ws")
    agent.post = lambda path, body, timeout=40: sent.update(body) or {"lease": None}
    agent.heartbeat_once()
    assert sent["workspace_root"] == "/srv/dispatch/ws"
    assert sent["backend"] == "docker"
    assert sent["protocol"] == 2


def test_start_rejects_different_generation_for_active_job():
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", slots=1)
    entered, release = threading.Event(), threading.Event()

    def execute(lease):
        entered.set()
        release.wait(1)

    agent.execute = execute
    agent.start({"job": "bld-1", "generation": 1})
    assert entered.wait(1)
    agent.start({"job": "bld-1", "generation": 1})
    with pytest.raises(RuntimeError, match="refusing generation 2"):
        agent.start({"job": "bld-1", "generation": 2})
    assert agent.running == {"bld-1"}
    release.set()
    for _ in range(100):
        if not agent.running:
            break
        time.sleep(0.01)
    assert not agent.running


def test_heartbeat_reports_duplicate_generation_error():
    agent = agent_mod.Agent("worker-c", "http://srv", "tok")
    agent.running = {"bld-1"}
    agent._generations["bld-1"] = 1
    agent.post = lambda *args, **kwargs: {
        "lease": {"job": "bld-1", "generation": 2}}
    sent = []
    agent._send_log = lambda job_id, chunk, generation=None: sent.append(
        (job_id, chunk, generation))
    with pytest.raises(RuntimeError, match="refusing generation 2"):
        agent.heartbeat_once()
    assert sent and sent[0][0] == "bld-1" and sent[0][2] == 2
    assert "refusing generation 2" in sent[0][1]


def test_execute_forces_windows_inside_agent_root(tmp_path):
    seen = {}
    agent = agent_mod.Agent("worker-c", "http://srv", "tok",
                            cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: seen.setdefault(
                                "cmd", cmd) and 0)
    agent.post = lambda *a, **k: {}
    lease = {"job": "bld-1", "cmd": ["x"], "image": "img",
             "workspace": "/tmp/foreign/bld-1", "caches": [], "timeout_s": 5}
    agent.execute(lease)
    assert any(str(tmp_path / "ws" / "bld-1") in arg for arg in seen["cmd"])


def service_lease(workspace, **over):
    data = lease(str(workspace))
    data.update({
        "env": {"Z": "last", "A": "first"},
        "services": [{"name": "db", "image": "postgres:18",
                      "env": {"Z": "last", "A": "first"},
                      "ready": ["pg_isready", "-U", "db"]}],
    })
    data.update(over)
    return data


def command_result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_docker_cmd_env_network_and_service_command(tmp_path):
    data = service_lease(tmp_path / "ws" / "bld-1")
    cmd = agent_mod.docker_cmd(data, uid=1000, cache_root=str(tmp_path / "cache"),
                               network="dispatch-bld-1-net")
    assert cmd[cmd.index("--network") + 1] == "dispatch-bld-1-net"
    env_args = [cmd[index + 1] for index, arg in enumerate(cmd[:-1]) if arg == "-e"]
    assert env_args == ["HOME=/tmp", "A", "Z"]
    service_cmd = agent_mod.service_cmd(data, data["services"][0], "dispatch-bld-1-net")
    assert service_cmd[:2] == ["docker", "run"]
    assert service_cmd[service_cmd.index("--name") + 1] == "dispatch-bld-1-db"
    assert service_cmd[service_cmd.index("--network-alias") + 1] == "db"
    assert service_cmd[-1] == "postgres:18"
    assert [service_cmd[index + 1] for index, arg in enumerate(service_cmd[:-1])
            if arg == "-e"] == ["A", "Z"]
    assert "--init" in service_cmd and "no-new-privileges" in service_cmd
    assert service_cmd[service_cmd.index("--pids-limit") + 1] == "2048"
    assert "--user" not in service_cmd and "--cap-drop" not in service_cmd
    limited = agent_mod.service_cmd(dict(data, cpus=1.5, memory_mb=256),
                                    data["services"][0], "dispatch-bld-1-net")
    assert limited[limited.index("--cpus") + 1] == "0.75"
    assert limited[limited.index("--memory") + 1] == "128M"
    assert limited[limited.index("--memory-swap") + 1] == "128M"
    with pytest.raises(ValueError):
        agent_mod.docker_cmd(dict(data, env={"BAD-NAME": "x"}), 1000, str(tmp_path / "c"))
    with pytest.raises(ValueError):
        agent_mod.docker_cmd(data, 1000, str(tmp_path / "c"), network="-bad")
    with pytest.raises(ValueError):
        agent_mod.service_cmd(data, data["services"][0], "-bad")


def test_services_start_ready_job_and_cleanup(tmp_path):
    calls, job_commands, posts = [], [], []
    killed, removed_networks = [], []

    def command(cmd, timeout=None, env=None):
        calls.append(cmd)
        if cmd[:3] == ["docker", "network", "create"] or cmd[:2] in (
                ["docker", "run"], ["docker", "exec"]):
            return command_result()
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        network_remover=removed_networks.append, killer=killed.append,
        runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: job_commands.append(cmd) or 0)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1", generation=1)) == 0
    assert len(job_commands) == 1
    assert job_commands[0][job_commands[0].index("--network") + 1] == "dispatch-bld-1-net"
    probe = next(cmd for cmd in calls if cmd[:2] == ["docker", "exec"])
    assert probe == ["docker", "exec", "dispatch-bld-1-db", "pg_isready", "-U", "db"]
    assert killed == ["dispatch-bld-1", "dispatch-bld-1-db"]
    assert removed_networks == ["dispatch-bld-1-net"]
    assert all(body["generation"] == 1 for path, body in posts
               if path.endswith("/services"))
    assert posts[-1][0].endswith("/finish") and posts[-1][1]["exit"] == 0


def test_service_startup_failure_cleans_up_without_job(tmp_path):
    killed, removed_networks, job_calls, posts = [], [], [], []

    def command(cmd, timeout=None, env=None):
        if cmd[:3] == ["docker", "network", "create"]:
            return command_result()
        if cmd[:2] == ["docker", "run"]:
            return command_result(1, stderr="startup boom")
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        network_remover=removed_networks.append, killer=killed.append,
        runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 125
    assert not job_calls
    assert killed == ["dispatch-bld-1-db"]
    assert removed_networks == ["dispatch-bld-1-net"]
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent error:" in logs and "service db failed to start" in logs
    assert "startup boom" in logs
    final_states = [body for path, body in posts if path.endswith("/services")][-1]
    assert final_states["services"][0]["state"] == "failed"


def test_network_create_failure_cleans_up(tmp_path):
    removed_networks, job_calls = [], []

    def command(cmd, timeout=None, env=None):
        if cmd[:3] == ["docker", "network", "create"]:
            return command_result(1, stderr="network boom")
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        network_remover=removed_networks.append,
        runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda *args, **kwargs: {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 125
    assert not job_calls and removed_networks == ["dispatch-bld-1-net"]


def test_service_readiness_timeout_is_bounded_and_cleaned(tmp_path):
    clock = {"now": 0.0}
    sleeps, probes, killed, removed_networks, job_calls = [], [], [], [], []

    def command(cmd, timeout=None, env=None):
        if cmd[:3] == ["docker", "network", "create"] or cmd[:2] == ["docker", "run"]:
            return command_result()
        if cmd[:2] == ["docker", "exec"]:
            probes.append(cmd)
            return command_result(1, stdout="not ready")
        raise AssertionError(cmd)

    def sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        network_remover=removed_networks.append, killer=killed.append,
        runner=lambda *args, **kwargs: job_calls.append(args), clock=lambda: clock["now"],
        sleep=sleep, service_ready_timeout=1)
    agent.post = lambda *args, **kwargs: {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 125
    assert len(probes) >= 2 and sleeps
    assert not job_calls and killed == ["dispatch-bld-1-db"]
    assert removed_networks == ["dispatch-bld-1-net"]


def test_service_probe_exception_reports_service(tmp_path):
    removed_networks = []

    def command(cmd, timeout=None, env=None):
        if cmd[:3] == ["docker", "network", "create"] or cmd[:2] == ["docker", "run"]:
            return command_result()
        if cmd[:2] == ["docker", "exec"]:
            raise OSError("probe unavailable")
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        network_remover=removed_networks.append, killer=lambda name: None)
    posts = []
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 125
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "service db readiness probe failed" in logs
    assert "probe unavailable" not in logs
    assert removed_networks == ["dispatch-bld-1-net"]


@pytest.mark.parametrize("probe_code", [0, 1])
def test_cancel_during_readiness_prevents_job_and_cleans_up(tmp_path, probe_code):
    killed, removed_networks, job_calls = [], [], []
    agent = None

    def command(cmd, timeout=None, env=None):
        if cmd[:3] == ["docker", "network", "create"] or cmd[:2] == ["docker", "run"]:
            return command_result()
        if cmd[:2] == ["docker", "exec"]:
            agent.kill("bld-1")
            return command_result(probe_code, stderr="cancelled")
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        network_remover=removed_networks.append, killer=killed.append,
        runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda *args, **kwargs: {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 125
    assert not job_calls
    assert "dispatch-bld-1-db" in killed and "dispatch-bld-1" in killed
    assert removed_networks == ["dispatch-bld-1-net"]


def test_cancel_before_readiness_probe():
    event = threading.Event()
    event.set()
    agent = agent_mod.Agent("worker-c", "http://srv", "tok")
    service = service_lease("/tmp/unused")["services"][0]
    with pytest.raises(agent_mod._JobCancelled):
        agent._wait_ready("bld-1", service, "dispatch-bld-1-db", event)


def test_cancel_before_container_start(tmp_path):
    job_calls = []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok",
                            workspace_root=str(tmp_path / "ws"),
                            cache_root=str(tmp_path / "cache"), killer=lambda name: None,
                            runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda *args, **kwargs: {}
    agent.kill("bld-1")
    assert agent.execute(lease(str(tmp_path / "ws" / "bld-1"))) == 125
    assert not job_calls


def test_cancel_after_docker_cmd_prevents_job(tmp_path, monkeypatch):
    killed, job_calls = [], []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok",
                            workspace_root=str(tmp_path / "ws"),
                            cache_root=str(tmp_path / "cache"), killer=killed.append,
                            runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda *args, **kwargs: {}
    original = agent_mod.docker_cmd

    def canceling_docker_cmd(*args, **kwargs):
        cmd = original(*args, **kwargs)
        agent.kill("bld-1")
        return cmd

    monkeypatch.setattr(agent_mod, "docker_cmd", canceling_docker_cmd)
    assert agent.execute(lease(str(tmp_path / "ws" / "bld-1"))) == 125
    assert not job_calls and killed == ["dispatch-bld-1"]


def test_native_services_rejected_and_env_forwarded(tmp_path, monkeypatch):
    posts = []
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = {"job": "bld-1", "cmd": ["echo", "ok"],
            "workspace": str(tmp_path / "ws" / "bld-1"), "caches": [],
            "services": [{"name": "db", "image": "postgres:18", "ready": "pg_isready"}]}
    assert agent.execute(data) == 125
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "services require the docker backend" in logs
    data.pop("services")
    data["install"] = ["apt-get update"]
    assert agent.execute(data) == 125
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "install requires the docker backend" in logs
    seen = {}

    def fake_native(cmd, cwd, on_line, timeout=None, on_proc=None, env=None):
        seen["env"] = env
        return 0

    monkeypatch.setattr(agent_mod, "_native_runner", fake_native)
    data.pop("install")
    data["env"] = {"A": "one"}
    assert agent.execute(data) == 0
    assert seen["env"] == {"A": "one"}


def test_docker_network_helpers_and_sweeps(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["docker", "network", "ls"]:
            return SimpleNamespace(returncode=0, stdout="dispatch-active-net\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(agent_mod.subprocess, "run", fake_run)
    assert agent_mod._run_command(["docker", "version"]).returncode == 0
    assert agent_mod.docker_network_ls() == ["dispatch-active-net"]
    assert agent_mod.docker_network_rm("dispatch-old-net") is True
    removed = []
    assert agent_mod.sweep_networks(
        {"active"}, lister=lambda: ["dispatch-active-net", "dispatch-old-net"],
        remove=removed.append) == ["dispatch-old-net"]
    assert removed == ["dispatch-old-net"]
    removed_containers = []
    assert agent_mod.sweep_containers(
        {"active"}, ps=lambda: ["dispatch-active", "dispatch-active-db", "dispatch-active-old",
                                "dispatch-orphan"], remove=removed_containers.append,
        keep={"dispatch-active-db"}) == ["dispatch-active-old", "dispatch-orphan"]
    assert removed_containers == ["dispatch-active-old", "dispatch-orphan"]
    monkeypatch.setattr(agent_mod.subprocess, "run",
                        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""))
    assert agent_mod.docker_network_ls() == []
    assert agent_mod.docker_network_rm("dispatch-old-net") is False

    def missing(*args, **kwargs):
        raise OSError("docker missing")

    monkeypatch.setattr(agent_mod.subprocess, "run", missing)
    assert agent_mod.docker_network_ls() == []
    assert agent_mod.docker_network_rm("dispatch-old-net") is False


def test_agent_housekeep_sweeps_networks_and_cleanup_is_best_effort(tmp_path):
    removed, killed = [], []
    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", workspace_root=str(tmp_path / "ws"),
        cache_root=str(tmp_path / "cache"),
        ps=lambda: ["dispatch-active", "dispatch-active-db", "dispatch-active-old"],
        killer=killed.append,
        network_lister=lambda: ["dispatch-active-net", "dispatch-old-net"],
        network_remover=removed.append, image_pruner=lambda: False)
    agent.running = {"active"}
    agent._track_service("active", "dispatch-active-db")
    result = agent.housekeep(now=1000)
    assert result["networks"] == ["dispatch-old-net"] and removed == ["dispatch-old-net"]
    assert result["containers"] == ["dispatch-active-old"] and killed == ["dispatch-active-old"]

    def fail(value):
        raise OSError("already gone")

    agent.killer = fail
    agent.network_remover = fail
    agent._track_service("bld-1", "dispatch-bld-1-db")
    agent._track_network("bld-1", "dispatch-bld-1-net")
    agent.running.add("bld-1")
    assert agent._cleanup_services("bld-1") is False
    assert "bld-1" in agent._service_containers and "bld-1" in agent._networks
    assert "bld-1" in agent._pending_cleanup and "bld-1" in agent.running
    agent.killer = lambda name: True
    agent.network_remover = lambda name: True
    assert agent._finish_cleanup("bld-1") is True
    assert "bld-1" not in agent._service_containers and "bld-1" not in agent._networks
    assert "bld-1" not in agent._pending_cleanup and "bld-1" not in agent.running


def test_failed_cleanup_is_retried_by_housekeep(tmp_path):
    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", workspace_root=str(tmp_path / "ws"),
        cache_root=str(tmp_path / "cache"), ps=lambda: [], network_lister=lambda: [],
        killer=lambda name: False, network_remover=lambda name: False,
        image_pruner=lambda: False)
    agent.running = {"bld-1"}
    agent._track_service("bld-1", "dispatch-bld-1-db")
    agent._track_network("bld-1", "dispatch-bld-1-net")
    agent.execute = lambda lease: None
    agent._run_and_forget({"job": "bld-1"})
    assert "bld-1" in agent.running and "bld-1" in agent._pending_cleanup
    assert "bld-1" in agent._service_containers and "bld-1" in agent._networks
    agent.housekeep(now=1000)
    assert "bld-1" in agent.running and "bld-1" in agent._pending_cleanup
    heartbeats = []
    agent.post = lambda path, body, timeout=40: heartbeats.append(body) or {}
    agent.heartbeat_once()
    assert heartbeats[-1]["running"] == ["bld-1"]
    agent.killer = lambda name: True
    agent.network_remover = lambda name: True
    agent.housekeep(now=2000)
    assert "bld-1" not in agent.running and "bld-1" not in agent._pending_cleanup
    assert "bld-1" not in agent._service_containers and "bld-1" not in agent._networks
    agent.heartbeat_once()
    assert heartbeats[-1]["running"] == []


def test_housekeep_does_not_release_blocked_execute(tmp_path):
    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", workspace_root=str(tmp_path / "ws"),
        cache_root=str(tmp_path / "cache"), ps=lambda: [], network_lister=lambda: [],
        killer=lambda name: False, network_remover=lambda name: False,
        image_pruner=lambda: False)
    entered, release = threading.Event(), threading.Event()

    def execute(lease):
        entered.set()
        release.wait(2)
        return 0

    agent.execute = execute
    agent.start({"job": "bld-1"})
    assert entered.wait(1)
    agent._track_service("bld-1", "dispatch-bld-1-db")
    agent._track_network("bld-1", "dispatch-bld-1-net")
    assert agent._cleanup_services("bld-1") is False
    agent.killer = lambda name: True
    agent.network_remover = lambda name: True
    agent.housekeep(now=1000)
    assert "bld-1" in agent.running and not release.is_set()
    assert agent._release_job("bld-1") is False
    assert "bld-1" in agent.running
    heartbeats = []
    agent.post = lambda path, body, timeout=40: heartbeats.append(body) or {}
    agent.heartbeat_once()
    assert heartbeats[-1]["running"] == ["bld-1"]
    release.set()
    for _ in range(100):
        if "bld-1" not in agent.running:
            break
        time.sleep(0.01)
    assert "bld-1" not in agent.running
    assert "bld-1" not in agent._pending_release
    agent.heartbeat_once()
    assert heartbeats[-1]["running"] == []


def test_housekeep_cleanup_retry_excludes_new_start(tmp_path):
    cleanup_entered = threading.Event()
    allow_cleanup = threading.Event()
    start_attempted = threading.Event()
    events = []

    def killer(name):
        if name == "dispatch-old-db":
            cleanup_entered.set()
            allow_cleanup.wait(2)
            events.append("cleanup_done")
        return True

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", slots=2, workspace_root=str(tmp_path / "ws"),
        cache_root=str(tmp_path / "cache"), ps=lambda: [], network_lister=lambda: [],
        killer=killer, network_remover=lambda name: True, image_pruner=lambda: False)
    agent.running = {"old"}
    agent._track_service("old", "dispatch-old-db")
    agent._pending_cleanup.add("old")
    agent.execute = lambda lease: 0
    housekeep_thread = threading.Thread(target=lambda: agent.housekeep(now=1000))
    housekeep_thread.start()
    assert cleanup_entered.wait(1)
    locked = agent._lock.acquire(blocking=False)
    if locked:
        agent._lock.release()
    assert not locked

    def start_new():
        start_attempted.set()
        agent.start({"job": "new"})
        events.append("start_done")

    start_thread = threading.Thread(target=start_new)
    start_thread.start()
    assert start_attempted.wait(1)
    assert "start_done" not in events
    allow_cleanup.set()
    housekeep_thread.join(2)
    start_thread.join(2)
    assert not housekeep_thread.is_alive() and not start_thread.is_alive()
    assert events.index("cleanup_done") < events.index("start_done")


def test_main_container_cleanup_failure_retains_running_until_success(tmp_path):
    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", workspace_root=str(tmp_path / "ws"),
        cache_root=str(tmp_path / "cache"), ps=lambda: [], network_lister=lambda: [],
        killer=lambda name: False, network_remover=lambda name: True,
        image_pruner=lambda: False)
    agent.running = {"bld-1"}
    agent._track_service("bld-1", "dispatch-bld-1")
    agent.execute = lambda lease: None
    agent._run_and_forget({"job": "bld-1"})
    assert "bld-1" in agent.running and "bld-1" in agent._pending_release
    assert "dispatch-bld-1" in agent._service_containers["bld-1"]
    agent.housekeep(now=1000)
    assert "bld-1" in agent.running
    heartbeats = []
    agent.post = lambda path, body, timeout=40: heartbeats.append(body) or {}
    agent.heartbeat_once()
    assert heartbeats[-1]["running"] == ["bld-1"]
    agent.killer = lambda name: True
    agent.housekeep(now=2000)
    assert "bld-1" not in agent.running and "bld-1" not in agent._pending_release
    assert "bld-1" not in agent._service_containers
    agent.heartbeat_once()
    assert heartbeats[-1]["running"] == []


def test_docker_spawn_cancellation_kills_instead_of_returning_zero(tmp_path, monkeypatch):
    event = threading.Event()
    killed = []

    class Proc:
        stdout = iter([])

        def wait(self):
            return 0

        def poll(self):
            return None

        def kill(self):
            killed.append("proc")

    def popen(*args, **kwargs):
        event.set()
        return Proc()

    monkeypatch.setattr(agent_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(agent_mod, "docker_kill", lambda name: killed.append(name) or True)

    def custom_runner(cmd, on_line, timeout=None, env=None, cancel_event=None):
        return agent_mod._docker_runner(cmd, on_line, timeout, env=env,
                                        cancel_event=cancel_event)

    agent = agent_mod.Agent("worker-c", "http://srv", "tok",
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"),
                            killer=lambda name: None, runner=custom_runner)
    agent._cancel_events["bld-1"] = event
    agent.post = lambda *args, **kwargs: {}
    data = lease(str(tmp_path / "ws" / "bld-1"))
    data["timeout_s"] = 10
    assert agent.execute(data) == 125
    assert "dispatch-bld-1" in killed and "proc" in killed


def test_native_spawn_cancellation_kills_instead_of_returning_zero(tmp_path, monkeypatch):
    event = threading.Event()
    killed = []

    class Proc:
        pid = 123
        stdout = iter([])

        def wait(self):
            return 0

    def popen(*args, **kwargs):
        event.set()
        return Proc()

    monkeypatch.setattr(agent_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(agent_mod, "_kill_process_group", killed.append)
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"))
    agent._cancel_events["bld-1"] = event
    agent.post = lambda *args, **kwargs: {}
    data = {"job": "bld-1", "cmd": ["true"], "workspace": str(tmp_path / "ws" / "bld-1"),
            "caches": []}
    assert agent.execute(data) == 125
    assert len(killed) == 1 and killed[0].pid == 123


def test_native_runner_cancel_after_registration_returns_125(tmp_path, monkeypatch):
    event = threading.Event()
    event.set()
    killed = []

    class Proc:
        stdout = iter([])

        def wait(self):
            return 0

    monkeypatch.setattr(agent_mod.subprocess, "Popen", lambda *args, **kwargs: Proc())
    monkeypatch.setattr(agent_mod, "_kill_process_group", killed.append)
    code = agent_mod._native_runner(
        ["echo", "ok"], str(tmp_path), lambda line: None,
        on_proc=lambda proc: False, cancel_event=event)
    assert code == 125 and killed


@pytest.mark.parametrize("runner_name", ["docker", "native"])
@pytest.mark.parametrize("during", ["stream", "wait", "eof"])
def test_runner_cancellation_during_stream_or_wait(runner_name, during, tmp_path, monkeypatch):
    event = threading.Event()
    killed = []

    class Stdout:
        def __init__(self):
            self.calls = 0

        def __iter__(self):
            return self

        def __next__(self):
            if during == "stream":
                self.calls += 1
                if self.calls == 1:
                    return "line\n"
                event.set()
                return "line2\n"
            if during == "eof":
                self.calls += 1
                if self.calls == 1:
                    return "line\n"
                event.set()
                raise StopIteration
            return "line\n"

    class Proc:
        pid = 123

        def __init__(self):
            self.stdout = Stdout() if during in ("stream", "eof") else iter(["line\n"])

        def wait(self):
            if during == "wait":
                event.set()
            return 0

        def poll(self):
            return None

        def kill(self):
            killed.append("proc")

    proc = Proc()
    monkeypatch.setattr(agent_mod.subprocess, "Popen", lambda *args, **kwargs: proc)
    monkeypatch.setattr(agent_mod, "docker_kill", lambda name: killed.append(name) or True)
    monkeypatch.setattr(agent_mod, "_kill_process_group", killed.append)
    if runner_name == "docker":
        code = agent_mod._docker_runner(
            ["docker", "run", "--name", "dispatch-x", "img"], lambda line: None,
            cancel_event=event)
    else:
        code = agent_mod._native_runner(
            ["echo", "ok"], str(tmp_path), lambda line: None, cancel_event=event)
    assert code == 125 and killed


def test_readiness_argv_is_literal_for_lists_and_shell_for_strings():
    probes = []

    def command(cmd, timeout=None, env=None):
        probes.append(cmd)
        return command_result()

    agent = agent_mod.Agent("worker-c", "http://srv", "tok", command_runner=command)
    service = {"name": "db", "ready": ["$(echo bad)"]}
    agent._wait_ready("bld-1", service, "container", threading.Event())
    assert probes[-1] == ["docker", "exec", "container", "$(echo bad)"]
    service["ready"] = "pg_isready -U db"
    agent._wait_ready("bld-1", service, "container", threading.Event())
    assert probes[-1] == ["docker", "exec", "container", "sh", "-c", "pg_isready -U db"]


def test_execute_passes_env_through_runner_seams_not_argv(tmp_path):
    seen = {"commands": []}

    def command(cmd, timeout=None, env=None):
        seen["commands"].append((cmd, env))
        return command_result()

    def run_job(cmd, on_line, timeout=None, env=None, cancel_event=None):
        seen["job_cmd"] = cmd
        seen["job_env"] = env
        return 0

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command, runner=run_job,
        killer=lambda name: None, network_remover=lambda name: None)
    agent.post = lambda *args, **kwargs: {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 0
    assert seen["job_env"] == {"Z": "last", "A": "first"}
    service_start = next(cmd for cmd, env in seen["commands"] if cmd[:2] == ["docker", "run"])
    service_env = next(env for cmd, env in seen["commands"] if cmd[:2] == ["docker", "run"])
    assert service_env == {"Z": "last", "A": "first"}
    assert all("first" not in arg and "last" not in arg for arg in seen["job_cmd"])
    assert all("first" not in arg and "last" not in arg for arg in service_start)


def test_docker_process_edges_merge_env_into_subprocess_env(monkeypatch):
    seen = {}

    class Proc:
        stdout = iter([])

        def wait(self):
            return 0

    def popen(cmd, **kwargs):
        seen["popen"] = kwargs
        return Proc()

    monkeypatch.setattr(agent_mod.subprocess, "Popen", popen)
    assert agent_mod._docker_runner(["docker", "run", "img"], lambda line: None,
                                    env={"A": "one"}) == 0
    assert seen["popen"]["env"]["A"] == "one"

    def run(cmd, **kwargs):
        seen["run"] = kwargs
        return command_result()

    monkeypatch.setattr(agent_mod.subprocess, "run", run)
    assert agent_mod._run_command(["docker", "run", "img"], env={"B": "two"}).returncode == 0
    assert seen["run"]["env"]["B"] == "two"


@pytest.mark.parametrize("backend", ["docker", "native"])
def test_kill_releases_running_only_after_execute_thread_exits(backend):
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", backend=backend,
                            killer=lambda name: None)
    entered, release = threading.Event(), threading.Event()

    def execute(lease):
        entered.set()
        release.wait(1)

    agent.execute = execute
    agent.start({"job": "bld-1"})
    assert entered.wait(1)
    agent.kill("bld-1")
    assert "bld-1" in agent.running
    release.set()
    for _ in range(100):
        if "bld-1" not in agent.running:
            break
        time.sleep(0.01)
    assert "bld-1" not in agent.running


def test_network_setup_execute_deadline_reports_124_and_cleans_up(tmp_path):
    clock = {"now": 0.0}
    removed, job_calls, posts = [], [], []

    def command(cmd, timeout=None, env=None):
        if cmd[:3] == ["docker", "network", "create"]:
            clock["now"] = 2.0
            return command_result()
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command, clock=lambda: clock["now"],
        network_remover=removed.append, killer=lambda name: None,
        runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = service_lease(tmp_path / "ws" / "bld-1", timeout_s=1)
    assert agent.execute(data) == 124
    assert not job_calls and removed == ["dispatch-bld-1-net"]
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent: job timed out after 1s" in logs
    assert posts[-1][1]["exit"] == 124


def test_readiness_execute_deadline_reports_124_and_cleans_up(tmp_path):
    clock = {"now": 0.0}
    removed, job_calls, posts = [], [], []

    def command(cmd, timeout=None, env=None):
        if cmd[:3] == ["docker", "network", "create"] or cmd[:2] == ["docker", "run"]:
            return command_result()
        if cmd[:2] == ["docker", "exec"]:
            clock["now"] = 2.0
            return command_result()
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command, clock=lambda: clock["now"],
        network_remover=removed.append, killer=lambda name: None,
        runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = service_lease(tmp_path / "ws" / "bld-1", timeout_s=1)
    assert agent.execute(data) == 124
    assert not job_calls and removed == ["dispatch-bld-1-net"]
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent: job timed out after 1s" in logs
    assert posts[-1][1]["exit"] == 124


def test_deadline_and_setup_exception_edges():
    clock = {"now": 2.0}
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", clock=lambda: clock["now"])
    service = {"name": "db", "ready": "true"}
    with pytest.raises(TimeoutError):
        agent._wait_ready("bld-1", service, "container", threading.Event(), execute_deadline=1)

    clock["now"] = 0.0

    def fail_probe(cmd, timeout=None, env=None):
        clock["now"] = 2.0
        raise OSError("probe failed")

    agent.command_runner = fail_probe
    with pytest.raises(TimeoutError):
        agent._wait_ready("bld-1", service, "container", threading.Event(), execute_deadline=1)

    clock["now"] = 0.0

    def fail_setup(cmd, timeout=None, env=None):
        raise OSError("setup failed")

    agent.command_runner = fail_setup
    with pytest.raises(OSError, match="setup failed"):
        agent._setup_command(["docker", "network", "create"], deadline=10)


def test_no_sidecar_slow_setup_passes_remaining_timeout(tmp_path, monkeypatch):
    clock = {"now": 0.0}
    seen = {}
    original = agent_mod.docker_cmd

    def slow_docker_cmd(*args, **kwargs):
        clock["now"] += 5
        return original(*args, **kwargs)

    def runner(cmd, on_line, timeout=None, env=None, cancel_event=None):
        seen["timeout"] = timeout
        return 0

    monkeypatch.setattr(agent_mod, "docker_cmd", slow_docker_cmd)
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", clock=lambda: clock["now"],
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"),
                            runner=runner)
    agent.post = lambda *args, **kwargs: {}
    data = lease(str(tmp_path / "ws" / "bld-1"))
    data["timeout_s"] = 10
    assert agent.execute(data) == 0 and seen["timeout"] == 5


def test_zero_remaining_timeout_never_invokes_runner(tmp_path, monkeypatch):
    clock = {"now": 0.0}
    invoked, posts = [], []
    original = agent_mod.docker_cmd

    def slow_docker_cmd(*args, **kwargs):
        clock["now"] += 10
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "docker_cmd", slow_docker_cmd)
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", clock=lambda: clock["now"],
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"),
                            runner=lambda *args, **kwargs: invoked.append(args))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = lease(str(tmp_path / "ws" / "bld-1"))
    data["timeout_s"] = 10
    assert agent.execute(data) == 124 and not invoked
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent: job timed out after 10s" in logs


def test_runner_return_after_deadline_reports_124(tmp_path):
    clock = {"now": 0.0}
    killed = []

    def runner(cmd, on_line, timeout=None, env=None, cancel_event=None):
        clock["now"] = 10.0
        return 0

    agent = agent_mod.Agent("worker-c", "http://srv", "tok", clock=lambda: clock["now"],
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"),
                            runner=runner,
                            killer=killed.append)
    agent.post = lambda *args, **kwargs: {}
    data = lease(str(tmp_path / "ws" / "bld-1"))
    data["timeout_s"] = 10
    assert agent.execute(data) == 124 and killed == ["dispatch-bld-1"]


@pytest.mark.parametrize("during_setup", [False, True])
def test_native_prestart_cancellation_skips_runner(tmp_path, monkeypatch, during_setup):
    event = threading.Event()
    calls, posts = [], []
    agent = agent_mod.Agent("mac-worker", "http://srv", "tok", backend="native",
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"))
    agent._cancel_events["bld-1"] = event
    original_native_cmd = agent_mod.native_cmd

    def native_cmd(*args, **kwargs):
        calls.append("cmd")
        if during_setup:
            event.set()
        return original_native_cmd(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "native_cmd", native_cmd)
    monkeypatch.setattr(agent_mod, "_native_runner",
                        lambda *args, **kwargs: calls.append("runner") or 0)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    if not during_setup:
        event.set()
    data = {"job": "bld-1", "cmd": ["true"], "workspace": str(tmp_path / "ws" / "bld-1"),
            "caches": []}
    assert agent.execute(data) == 125 and "runner" not in calls
    assert calls == (["cmd"] if during_setup else [])
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "job cancelled before native start" in logs


def test_legacy_custom_runner_rejects_env_clearly(tmp_path):
    invoked, posts = [], []

    def legacy_runner(cmd, on_line, timeout=None):
        invoked.append(cmd)
        return 0

    agent = agent_mod.Agent("worker-c", "http://srv", "tok", runner=legacy_runner,
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = lease(str(tmp_path / "ws" / "bld-1"))
    data["env"] = {"A": "one"}
    assert agent.execute(data) == 125 and not invoked
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent error: configured runner does not support env" in logs
    agent.runner = agent_mod._docker_runner
    agent._check_runner_env()
    agent.runner = object()
    with pytest.raises(ValueError, match="configured runner does not support env"):
        agent._check_runner_env()


def test_legacy_custom_runner_rejects_missing_cancel_event(tmp_path):
    invoked, posts = [], []

    def legacy_runner(cmd, on_line, timeout=None, env=None):
        invoked.append(cmd)
        return 0

    agent = agent_mod.Agent("worker-c", "http://srv", "tok", runner=legacy_runner,
                            workspace_root=str(tmp_path / "ws"), cache_root=str(tmp_path / "cache"))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = lease(str(tmp_path / "ws" / "bld-1"))
    assert agent.execute(data) == 125 and not invoked
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent error: configured runner does not support cancellation" in logs


def test_docker_runner_zero_timeout_expires(monkeypatch):
    seen = {}

    class ImmediateTimer:
        def __init__(self, interval, callback):
            seen["interval"] = interval
            self.callback = callback

        def start(self):
            self.callback()

        def cancel(self):
            pass

    class Proc:
        stdout = iter([])

        def wait(self):
            return 0

    monkeypatch.setattr(agent_mod.subprocess, "Popen", lambda *args, **kwargs: Proc())
    monkeypatch.setattr(agent_mod.threading, "Timer", ImmediateTimer)
    assert agent_mod._docker_runner(["docker", "run"], lambda line: None, timeout=0) == 124
    assert seen["interval"] == 0


def test_docker_kill_status_absent_and_timeout(monkeypatch):
    def fake_run(cmd, **kwargs):
        assert kwargs["timeout"] == 30
        if cmd[1] == "kill":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(agent_mod.subprocess, "run", fake_run)
    assert agent_mod.docker_kill("dispatch-x") is True

    def absent(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="No such container")

    monkeypatch.setattr(agent_mod.subprocess, "run", absent)
    assert agent_mod.docker_kill("dispatch-x") is True

    def timeout(cmd, **kwargs):
        raise agent_mod.subprocess.TimeoutExpired(cmd, 30)

    monkeypatch.setattr(agent_mod.subprocess, "run", timeout)
    assert agent_mod.docker_kill("dispatch-x") is False


def test_resource_budget_is_shared_across_main_and_sidecars(tmp_path):
    data = service_lease(tmp_path / "ws" / "bld-1", cpus=3, memory_mb=256)
    data["services"].append({"name": "cache", "image": "redis:7", "env": {},
                             "ready": ["redis-cli", "ping"]})
    main = agent_mod.docker_cmd(data, uid=1000, cache_root=str(tmp_path / "cache"))
    services = [agent_mod.service_cmd(data, service, "net") for service in data["services"]]
    commands = [main] + services
    assert [cmd[cmd.index("--cpus") + 1] for cmd in commands] == ["1.0", "1.0", "1.0"]
    memories = [int(cmd[cmd.index("--memory") + 1][:-1]) for cmd in commands]
    assert memories == [86, 85, 85]
    assert sum(memories) == 256
    assert sum(float(cmd[cmd.index("--cpus") + 1]) for cmd in commands) == 3.0
    with pytest.raises(ValueError, match="at least 1 MiB"):
        agent_mod.docker_cmd(dict(data, memory_mb=2), 1000, str(tmp_path / "cache"))


def test_retry_preflight_cleans_stale_docker_identities(tmp_path):
    calls, killed, removed_networks = [], [], []

    def command(cmd, timeout=None, env=None):
        calls.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            return command_result(stdout="stale-container\n")
        if cmd[:3] == ["docker", "network", "ls"]:
            return command_result(stdout="stale-network\n")
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        killer=lambda name: killed.append(name) or True,
        network_remover=lambda name: removed_networks.append(name) or True,
        runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0)
    agent.post = lambda *args, **kwargs: {}
    data = dict(lease(str(tmp_path / "ws" / "bld-1")), generation=2)
    assert agent.execute(data) == 0
    assert calls[0][:2] == ["docker", "ps"] and calls[1][:3] == ["docker", "network", "ls"]
    assert killed[0] == "stale-container" and removed_networks == ["stale-network"]


def test_first_attempt_skips_retry_preflight(tmp_path):
    calls = []

    def command(cmd, timeout=None, env=None):
        calls.append(cmd)
        raise AssertionError("first attempt must not list stale resources")

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0)
    agent.post = lambda *args, **kwargs: {}
    assert agent.execute(lease(str(tmp_path / "ws" / "bld-1"))) == 0
    assert calls == []


def test_retry_preflight_failure_blocks_start_and_reports_125(tmp_path):
    job_calls, posts = [], []

    def command(cmd, timeout=None, env=None):
        if cmd[:2] == ["docker", "ps"]:
            return command_result(stdout="stale-container\n")
        if cmd[:3] == ["docker", "network", "ls"]:
            return command_result()
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        killer=lambda name: False, network_remover=lambda name: True,
        runner=lambda *args, **kwargs: job_calls.append(args))
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = dict(lease(str(tmp_path / "ws" / "bld-1")), generation=2)
    assert agent.execute(data) == 125
    assert not job_calls
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent error:" in logs and "preflight cleanup failed" in logs
    assert "stale-container" in logs


def test_service_health_monitor_requires_two_failures_and_kills_main():
    service = service_lease("/tmp/unused")["services"][0]
    results = iter([
        command_result(1, stdout="first crash"),
        command_result(0),
        command_result(1, stdout="second crash"),
        command_result(1, stdout="persistent crash"),
    ])
    killed, posts, lines = [], [], []

    def command(cmd, timeout=None, env=None):
        return next(results)

    agent = agent_mod.Agent("worker-c", "http://srv", "tok", command_runner=command,
                            killer=lambda name: killed.append(name) or True)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    states = [{"name": "db", "state": "ready"}]
    waits = iter([False, False, False, False])
    failure = {}
    agent._service_health_monitor(
        "bld-1", [service], states, threading.Event(), lines.append, failure,
        wait=lambda _: next(waits))
    assert failure == {"db": "exit 1"}
    assert killed == ["dispatch-bld-1"]
    assert states[0]["state"] == "unhealthy"
    assert lines == ["agent error: service db became unhealthy during job\n"]
    assert any(path.endswith("/services") and body["services"][0]["state"] == "unhealthy"
               for path, body in posts)


def test_service_failure_kills_main_and_overrides_exit(tmp_path):
    ready_probes = 0
    monitor_probes = 0
    killed_event = threading.Event()
    killed, posts, threads = [], [], []

    def command(cmd, timeout=None, env=None):
        nonlocal ready_probes, monitor_probes
        if cmd[:3] == ["docker", "network", "create"] or cmd[:2] == ["docker", "run"]:
            return command_result()
        if cmd[:2] == ["docker", "exec"]:
            if not ready_probes:
                ready_probes += 1
                return command_result()
            monitor_probes += 1
            return command_result(1, stdout="db crashed")
        raise AssertionError(cmd)

    def health_wait(_):
        return monitor_probes >= 2

    def killer(name):
        killed.append(name)
        if name == "dispatch-bld-1":
            killed_event.set()
        return True

    def runner(cmd, on_line, timeout=None, env=None, cancel_event=None):
        assert killed_event.wait(1)
        return 0

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command, killer=killer,
        runner=runner, service_health_wait=health_wait)
    original_start = agent._start_service_health_monitor

    def start_monitor(*args, **kwargs):
        result = original_start(*args, **kwargs)
        threads.append(result[0])
        return result

    agent._start_service_health_monitor = start_monitor
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 125
    assert killed[0] == "dispatch-bld-1" and not threads[0].is_alive()
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent error: service db became unhealthy during job\n" in logs
    assert "db crashed" not in logs
    assert any(path.endswith("/services") and body["services"][0]["state"] == "unhealthy"
               for path, body in posts)
    finish = [body for path, body in posts if path.endswith("/finish")][-1]
    assert finish["exit"] == 125
    final_states = [body for path, body in posts if path.endswith("/services")][-1]
    assert final_states["services"][0]["state"] == "unhealthy"


def test_healthy_service_monitor_stops_and_reporting_is_best_effort(tmp_path, monkeypatch):
    threads = []

    def command(cmd, timeout=None, env=None):
        return command_result()

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        killer=lambda name: None, network_remover=lambda name: None,
        runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0,
        service_health_wait=lambda _: True)
    original_start = agent._start_service_health_monitor

    def start_monitor(*args, **kwargs):
        result = original_start(*args, **kwargs)
        threads.append(result[0])
        return result

    agent._start_service_health_monitor = start_monitor

    def post(path, body, timeout=40):
        if path.endswith("/services"):
            raise OSError("observability unavailable")
        return {}

    agent.post = post
    assert agent.execute(service_lease(tmp_path / "ws" / "bld-1")) == 0
    assert threads and not threads[0].is_alive()

    no_services = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"),
        runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0)
    no_services.post = lambda *args, **kwargs: {}
    monkeypatch.setattr(no_services, "_start_service_health_monitor",
                        lambda *args: (_ for _ in ()).throw(AssertionError("unexpected monitor")))
    assert no_services.execute(lease(str(tmp_path / "ws" / "bld-2"))) == 0


def test_resource_shares_default_and_service_command_append(tmp_path):
    data = service_lease(tmp_path / "ws" / "bld-1", cpus=2, memory_mb=128)
    cpu, memories = agent_mod.resource_shares(data)
    assert cpu == 1.0 and memories == [64, 64]
    extra = {"name": "cache", "image": "redis:7", "env": {}, "ready": "true"}
    cmd = agent_mod.service_cmd(data, extra, "net")
    assert cmd[cmd.index("--name") + 1] == "dispatch-bld-1-cache"
    assert cmd[cmd.index("--memory") + 1] == "42M"


def test_agent_health_option_validation_and_empty_report():
    with pytest.raises(ValueError, match="service_health_interval"):
        agent_mod.Agent("worker-c", "http://srv", "tok", service_health_interval=-1)
    with pytest.raises(ValueError, match="service_health_failures"):
        agent_mod.Agent("worker-c", "http://srv", "tok", service_health_failures=0)
    agent = agent_mod.Agent("worker-c", "http://srv", "tok")
    agent._report_service_states("bld-1", [])


def test_preflight_listing_and_removal_error_branches():
    def make_agent(command, killer=lambda name: True, remover=lambda name: True):
        return agent_mod.Agent("worker-c", "http://srv", "tok", command_runner=command,
                               killer=killer, network_remover=remover)

    def failed_lists(cmd, timeout=None, env=None):
        if cmd[:2] == ["docker", "ps"]:
            return command_result(1, stderr="ps boom")
        return command_result(1, stderr="network boom")

    with pytest.raises(RuntimeError) as excinfo:
        make_agent(failed_lists)._preflight_cleanup("bld-x")
    assert "ps boom" in str(excinfo.value) and "network boom" in str(excinfo.value)

    def failed_exceptions(cmd, timeout=None, env=None):
        raise OSError("docker unavailable")

    with pytest.raises(RuntimeError) as excinfo:
        make_agent(failed_exceptions)._preflight_cleanup("bld-x")
    assert "container listing failed" in str(excinfo.value)
    assert "network listing failed" in str(excinfo.value)

    def names(cmd, timeout=None, env=None):
        if cmd[:2] == ["docker", "ps"]:
            return command_result(stdout="c1\nc2\n")
        return command_result(stdout="n1\nn2\n")

    def killer(name):
        if name == "c1":
            raise OSError("kill boom")
        return False

    def remover(name):
        if name == "n1":
            raise OSError("network removal boom")
        return False

    with pytest.raises(RuntimeError) as excinfo:
        make_agent(names, killer=killer, remover=remover)._preflight_cleanup("bld-x")
    message = str(excinfo.value)
    assert "could not remove container c1" in message
    assert "could not remove container c2" in message
    assert "could not remove network n1" in message
    assert "could not remove network n2" in message


def test_service_health_monitor_exception_and_stop_branches():
    service = service_lease("/tmp/unused")["services"][0]
    agent = agent_mod.Agent("worker-c", "http://srv", "tok")
    agent._service_health_monitor(
        "bld-1", [service], [], threading.Event(), lambda line: None, {},
        wait=lambda _: (_ for _ in ()).throw(OSError("wait failed")))

    stop = threading.Event()
    second = dict(service, name="cache")

    def stop_during_probe(cmd, timeout=None, env=None):
        stop.set()
        return command_result()

    agent.command_runner = stop_during_probe
    agent._service_health_monitor("bld-1", [service, second],
                                  [{"name": "db", "state": "ready"},
                                   {"name": "cache", "state": "ready"}],
                                  stop, lambda line: None, {}, wait=lambda _: False)

    lines = []
    agent.command_runner = lambda cmd, timeout=None, env=None: (_ for _ in ()).throw(
        OSError("probe down"))
    agent.killer = lambda name: (_ for _ in ()).throw(OSError("kill failed"))
    failure = {}
    waits = iter([False, False])
    agent._service_health_monitor("bld-1", [service], [], threading.Event(), lines.append,
                                  failure, wait=lambda _: next(waits))
    assert failure == {"db": "probe failed"}
    assert len(lines) == 2 and "could not kill main container" in lines[1]
    assert "probe down" not in "\n".join(lines)


def test_execute_finally_reports_stopped_after_cleanup_failure(tmp_path, monkeypatch):
    posts = []

    def command(cmd, timeout=None, env=None):
        return command_result()

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        killer=lambda name: True, network_remover=lambda name: True,
        runner=lambda cmd, on_line, timeout=None, env=None, cancel_event=None: 0,
        service_health_wait=lambda _: True)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    calls = []

    def cleanup(job_id):
        calls.append(job_id)
        if len(calls) == 1:
            raise RuntimeError("cleanup boom")
        return True

    monkeypatch.setattr(agent, "_cleanup_services", cleanup)
    with pytest.raises(RuntimeError, match="cleanup boom"):
        agent.execute(service_lease(tmp_path / "ws" / "bld-1"))
    assert len(calls) == 2
    assert any(path.endswith("/services") and body["services"][0]["state"] == "stopped"
               for path, body in posts)


@pytest.mark.parametrize("backend", ["docker", "native"])
def test_execute_buffer_flush_preserves_concurrent_lines(tmp_path, monkeypatch, backend):
    workspace = tmp_path / "ws" / "bld-1"
    workspace.mkdir(parents=True)
    captured, sent = {}, []

    def send_log(job_id, chunk, generation=None):
        sent.append(chunk)
        if chunk == "initial\n":
            thread = threading.Thread(target=captured["on_line"], args=("concurrent\n",))
            thread.start()
            thread.join()

    def docker_runner(cmd, on_line, timeout=None, env=None, cancel_event=None):
        captured["on_line"] = on_line
        on_line("initial\n")
        return 0

    def native_runner(cmd, cwd, on_line, timeout=None, on_proc=None, env=None,
                      cancel_event=None):
        return docker_runner(cmd, on_line, timeout, env, cancel_event)

    kwargs = dict(cache_root=str(tmp_path / "cache"), workspace_root=str(tmp_path / "ws"),
                  killer=lambda name: True, network_remover=lambda name: True)
    if backend == "native":
        agent = agent_mod.Agent("worker-c", "http://srv", "tok", backend="native", **kwargs)
        monkeypatch.setattr(agent_mod, "_native_runner", native_runner)
    else:
        agent = agent_mod.Agent("worker-c", "http://srv", "tok", runner=docker_runner, **kwargs)
    agent._send_log = send_log
    agent.post = lambda *args, **kwargs: {}
    assert agent.execute(lease(str(workspace))) == 0
    assert sent == ["initial\n", "concurrent\n"]


def test_ready_probe_output_never_reaches_posts_or_logs(tmp_path):
    secret = "ready-probe-secret"

    def command(cmd, timeout=None, env=None):
        if cmd[:2] == ["docker", "exec"]:
            return command_result(1, stdout=secret, stderr="stderr-" + secret)
        return command_result()

    posts = []
    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        killer=lambda name: True, network_remover=lambda name: True,
        runner=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("runner ran")),
        service_ready_timeout=0)
    agent.service_poll_interval = 0
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = service_lease(tmp_path / "ws" / "bld-1")
    data["services"][0]["ready"] = ["echo", secret]
    assert agent.execute(data) == 125
    serialized = json.dumps(posts)
    assert secret not in serialized and "stderr-" + secret not in serialized
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert secret not in logs and "readiness probe failed" in logs


def test_install_dockerfile_build_cmd_and_image_tag():
    for bad in ("--bad", "", "bad image"):
        with pytest.raises(ValueError, match="invalid image"):
            agent_mod.install_dockerfile(bad, ["echo hi"])
    with pytest.raises(ValueError):
        agent_mod.install_dockerfile("img", ["bad\x00cmd"])
    dockerfile = agent_mod.install_dockerfile(
        "img", ["echo one", "echo two"], {"B": "2", "A": "1"})
    assert dockerfile.splitlines() == [
        "FROM img",
        "USER root",
        "ARG A",
        "ARG B",
        'RUN ["sh", "-c", "set -e; echo one\\necho two"]',
    ]
    tag = agent_mod.install_image_tag("sha256:base", ["echo one"], {"A": "1"})
    assert tag.startswith("dispatch-deps:") and len(tag) == len("dispatch-deps:") + 16
    assert tag == agent_mod.install_image_tag("sha256:base", ["echo one"], {"A": "1"})
    assert tag != agent_mod.install_image_tag("sha256:other", ["echo one"], {"A": "1"})
    assert tag != agent_mod.install_image_tag("sha256:base", ["echo two"], {"A": "1"})
    assert tag != agent_mod.install_image_tag("sha256:base", ["echo one"], {"A": "2"})
    build = agent_mod.install_build_cmd(
        tag, "/ctx/Dockerfile", "/ctx", {"B": "2", "A": "1"})
    assert build == [
        "docker", "build", "--label", "dispatch.deps=1", "--tag", tag,
        "--file", "/ctx/Dockerfile", "--build-arg", "A", "--build-arg", "B", "/ctx",
    ]


def test_install_image_reuses_cached_image_and_validates_base():
    install = ["apt-get update"]
    tag = agent_mod.install_image_tag("sha256:base", install)
    calls = []
    lines = []

    def command(cmd, timeout=None, env=None):
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            if cmd[-1] == "base":
                return command_result(0, stdout="sha256:base\n")
            if cmd[-1] == tag:
                return command_result(0, stdout="sha256:derived\n")
        raise AssertionError(cmd)

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", command_runner=command,
        runner=lambda *args, **kwargs: pytest.fail("cached install must not build"),
        clock=lambda: 0)
    lease_data = {"job": "bld-1", "image": "base", "install": install}
    assert agent._ensure_install_image(
        lease_data, install, lines.append, threading.Event(), 10) == tag
    assert calls == [
        ["docker", "image", "inspect", "--format={{.Id}}", "base"],
        ["docker", "image", "inspect", "--format={{.Id}}", tag]]
    assert lines == []
    for bad_image in ("--bad", "bad image"):
        with pytest.raises(ValueError, match="invalid image"):
            agent._ensure_install_image(
                {"job": "bld-1", "image": bad_image}, install, lines.append,
                threading.Event(), 10)

    def missing(cmd, timeout=None, env=None):
        if cmd[-1] == "base":
            return command_result(1, stdout="inspect boom")
        raise AssertionError(cmd)

    failing = agent_mod.Agent("worker-c", "http://srv", "tok", command_runner=missing,
                              clock=lambda: 0)
    with pytest.raises(RuntimeError, match="could not inspect base image base: inspect boom"):
        failing._ensure_install_image(
            {"job": "bld-1", "image": "base"}, install, lines.append,
            threading.Event(), 10)

    def blank(cmd, timeout=None, env=None):
        return command_result(0, stdout="\n")

    blank_agent = agent_mod.Agent("worker-c", "http://srv", "tok",
                                  command_runner=blank, clock=lambda: 0)
    with pytest.raises(RuntimeError, match="could not inspect base image base: image not found"):
        blank_agent._ensure_install_image(
            {"job": "bld-1", "image": "base"}, install, lines.append,
            threading.Event(), 10)


def test_install_image_builds_and_uses_derived_image(tmp_path):
    install = ["apt-get update"]
    tag = agent_mod.install_image_tag("sha256:base", install, {"A": "1"})
    calls, killed, builds, job_cmds, posts, dockerfiles = [], [], [], [], [], []

    def command(cmd, timeout=None, env=None):
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            if cmd[-1] == "python:3.14-slim":
                return command_result(0, stdout="sha256:base\n")
            return command_result(1, stderr="No such image")
        raise AssertionError(cmd)

    def runner(cmd, on_line, timeout=None, env=None, cancel_event=None):
        if cmd[:2] == ["docker", "build"]:
            dockerfile_path = cmd[cmd.index("--file") + 1]
            with open(dockerfile_path, encoding="utf-8") as handle:
                dockerfiles.append((dockerfile_path, handle.read()))
            builds.append((cmd, env, timeout))
            on_line("installed jq\n")
        else:
            job_cmds.append(cmd)
        return 0

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command, runner=runner,
        killer=killed.append, clock=lambda: 0)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    data = lease(str(tmp_path / "ws" / "bld-1"))
    data.update(install=install, env={"A": "1"})
    assert agent.execute(data) == 0
    assert len(builds) == 1
    build_cmd, build_env, build_timeout = builds[0]
    context = build_cmd[-1]
    assert build_env == {"A": "1"} and build_timeout == 600
    assert build_cmd == agent_mod.install_build_cmd(
        tag, os.path.join(context, "Dockerfile"), context, {"A": "1"})
    assert dockerfiles == [(
        os.path.join(context, "Dockerfile"),
        agent_mod.install_dockerfile("python:3.14-slim", install, {"A": "1"}))]
    assert not os.path.exists(context)
    assert killed == ["dispatch-bld-1"]
    assert len(job_cmds) == 1 and tag in job_cmds[0]
    logs = "".join(body.get("chunk", "") for path, body in posts if path.endswith("/log"))
    assert "agent: installing dependencies into %s\n" % tag in logs
    assert "installed jq\n" in logs
    assert not (tmp_path / "ws" / "bld-1").exists()


def test_install_image_error_and_cancel_paths():
    install = ["apt-get update"]

    def command_factory():
        def command(cmd, timeout=None, env=None):
            if cmd[:3] == ["docker", "image", "inspect"]:
                if cmd[-1] == "base":
                    return command_result(0, stdout="sha256:base\n")
                return command_result(1, stderr="missing")
            raise AssertionError(cmd)
        return command

    lease_data = {"job": "bld-1", "image": "base", "install": install}

    def make_agent(runner, *, command=None, clock=None):
        return agent_mod.Agent(
            "worker-c", "http://srv", "tok",
            command_runner=command or command_factory(),
            runner=runner, killer=lambda name: None,
            clock=clock or (lambda: 0))

    # Runner exception.
    with pytest.raises(RuntimeError, match="boom"):
        make_agent(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))._ensure_install_image(
            lease_data, install, lambda line: None, threading.Event(), 10)

    # Timeout from the build runner.
    with pytest.raises(TimeoutError, match="deadline exceeded"):
        make_agent(lambda *a, **k: 124)._ensure_install_image(
            lease_data, install, lambda line: None, threading.Event(), 10)

    # Nonzero build exit without cancellation.
    with pytest.raises(RuntimeError, match="dependency install failed with exit 2"):
        make_agent(lambda *a, **k: 2)._ensure_install_image(
            lease_data, install, lambda line: None, threading.Event(), 10)

    # Nonzero build exit while the job was cancelled.
    event = threading.Event()
    with pytest.raises(agent_mod._JobCancelled, match="cancelled during dependency install"):
        make_agent(lambda *a, **k: event.set() or 3)._ensure_install_image(
            lease_data, install, lambda line: None, event, 10)

    # Cancelled before the dependency build starts.
    event = threading.Event()
    event.set()
    with pytest.raises(agent_mod._JobCancelled, match="cancelled before dependency install"):
        make_agent(lambda *a, **k: 0)._ensure_install_image(
            lease_data, install, lambda line: None, event, 10)

    # Deadline expires between the cached-image check and the build.
    ticks = iter([0, 0, 0, 0, 0, 0, 10, 10])
    with pytest.raises(TimeoutError, match="deadline exceeded"):
        make_agent(lambda *a, **k: 0, clock=lambda: next(ticks))._ensure_install_image(
            lease_data, install, lambda line: None, threading.Event(), 10)

    # Runner seams missing env / cancellation support.
    with pytest.raises(ValueError, match="does not support env"):
        make_agent(lambda cmd, on_line, timeout=None, cancel_event=None: 0)._ensure_install_image(
            dict(lease_data, env={"A": "1"}), install, lambda line: None,
            threading.Event(), 10)
    with pytest.raises(ValueError, match="does not support cancellation"):
        make_agent(lambda cmd, on_line, timeout=None: 0)._ensure_install_image(
            lease_data, install, lambda line: None, threading.Event(), 10)


def test_parse_docker_images_sizes_dates_and_derived_flag():
    assert agent_mod.parse_image_size_mb("512B") == 0
    assert agent_mod.parse_image_size_mb("2kB") == 0
    assert agent_mod.parse_image_size_mb("10MB") == 10
    assert agent_mod.parse_image_size_mb("1.5GB") == 1536
    assert agent_mod.parse_image_size_mb("2TB") == 2 * 1024 * 1024
    assert agent_mod.parse_image_size_mb("bad") == 0
    assert agent_mod.parse_image_size_mb("1.2.3MB") == 0
    assert agent_mod.parse_image_size_mb(None) == 0
    assert agent_mod.parse_image_created("2026-12-31 18:46:05 +0000 UTC") > 0
    assert agent_mod.parse_image_created("2026-12-31 18:46:05") > 0
    assert agent_mod.parse_image_created("not-a-date") == 0
    assert agent_mod.parse_image_created(None) == 0
    images = agent_mod.parse_docker_images("\n".join([
        "dispatch-android-sdk:37|sha256:abc|4.37GB|2026-12-31 18:46:05 +0000 UTC",
        "dispatch-deps:e92db263bb83faec|sha256:def|10MB|bad-date",
        "<none>:<none>|sha256:xxx|0B|2026-01-01 00:00:00 +0000 UTC",
        "invalid-line",
        "|sha256:missing|1MB|2026-01-01 00:00:00 +0000 UTC",
    ]))
    assert images == [
        {"name": "dispatch-android-sdk:37", "id": "sha256:abc", "size_mb": 4475,
         "created": agent_mod.parse_image_created("2026-12-31 18:46:05 +0000 UTC"),
         "derived": False},
        {"name": "dispatch-deps:e92db263bb83faec", "id": "sha256:def", "size_mb": 10,
         "created": 0, "derived": True},
    ]
    assert agent_mod.parse_docker_images("") == []


def test_select_derived_prune_ttl_lru_and_unknown_ages():
    entries = [
        {"name": "base:1", "derived": False, "created": 1},
        {"name": "dispatch-deps:old", "derived": True, "created": 10},
        {"name": "dispatch-deps:mid", "derived": True, "created": 50},
        {"name": "dispatch-deps:new", "derived": True, "created": 95},
        {"name": "dispatch-deps:unknown", "derived": True, "created": 0},
        "not-a-dict",
    ]
    assert agent_mod.select_derived_prune(entries, 20, 2, now=100) == [
        "dispatch-deps:old", "dispatch-deps:mid"]
    assert agent_mod.select_derived_prune(entries, 0, 1, now=100) == [
        "dispatch-deps:unknown", "dispatch-deps:old", "dispatch-deps:mid"]
    assert agent_mod.select_derived_prune(entries, None, None, now=100) == []
    assert agent_mod.select_derived_prune([], 10, 0, now=100) == []
    recently_used = [
        {"name": "dispatch-deps:old-but-used", "derived": True, "created": 1,
         "last_used": 99},
        {"name": "dispatch-deps:expired", "derived": True, "created": 95,
         "last_used": 10},
    ]
    assert agent_mod.select_derived_prune(recently_used, 20, 5, now=100) == [
        "dispatch-deps:expired"]


def test_image_usage_persists_and_collect_inventory(tmp_path):
    cache = tmp_path / "cache"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    clock = {"now": 100.0}

    def command(cmd, timeout=None, env=None):
        return command_result(0, stdout=(
            "dispatch-deps:old|sha256:a|1MB|2026-01-01 00:00:00 +0000 UTC\n"))

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace), command_runner=command,
        clock=lambda: clock["now"])
    agent._mark_image_used("dispatch-deps:old")
    usage_file = cache / ".dispatch-deps-used.json"
    assert json.loads(usage_file.read_text()) == {"dispatch-deps:old": 100.0}
    agent._inventory = {"images": [{"name": "dispatch-deps:old"}, {"name": "other"}]}
    agent._mark_image_used("dispatch-deps:old")
    assert agent._inventory["images"][0]["last_used"] == 100.0
    assert agent._inventory["images"][1] == {"name": "other"}
    assert agent._collect_inventory()["images"][0]["last_used"] == 100.0

    other = agent_mod.Agent(
        "worker-d", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace), clock=lambda: clock["now"])
    assert other._usage() == {"dispatch-deps:old": 100.0}

    usage_file.write_text("{bad")
    assert agent_mod.Agent(
        "worker-e", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace))._usage() == {}
    usage_file.write_text(json.dumps({"a": 1, "b": True, "c": "x", "d": 2.5}))
    assert agent_mod.Agent(
        "worker-f", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace))._usage() == {"a": 1, "d": 2.5}
    usage_file.write_text("[]")
    assert agent_mod.Agent(
        "worker-g", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace))._usage() == {}

    failing = agent_mod.Agent(
        "worker-h", "http://srv", "tok", cache_root=str(tmp_path / "blocked"),
        workspace_root=str(workspace), clock=lambda: 5)
    original_makedirs = agent_mod.os.makedirs
    agent_mod.os.makedirs = lambda *a, **k: (_ for _ in ()).throw(OSError("denied"))
    try:
        failing._mark_image_used("dispatch-deps:x")
    finally:
        agent_mod.os.makedirs = original_makedirs
    assert failing._usage() == {"dispatch-deps:x": 5}


def test_collect_inventory_heartbeat_caches_and_fallbacks(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "blob").write_bytes(b"x" * (2 * 1024 * 1024))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    clock = {"now": 0.0}
    calls = []

    def command(cmd, timeout=None, env=None):
        calls.append(cmd)
        return command_result(0, stdout=(
            "dispatch-deps:old|sha256:aaa|1MB|2026-01-01 00:00:00 +0000 UTC\n"
            "python:3.14|sha256:bbb|500MB|2026-01-01 00:00:00 +0000 UTC\n"))

    sent = []
    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace), command_runner=command,
        clock=lambda: clock["now"])
    agent.post = lambda path, body, timeout=40: sent.append(body) or {"lease": None}
    agent.heartbeat_once()
    inventory = sent[-1]["inventory"]
    assert inventory["agent_version"] == agent_mod.__version__
    assert inventory["features"] == ["docker", "install", "services"]
    assert inventory["disk_free_mb"] > 0
    assert inventory["cache_used_mb"] == 2
    assert len(inventory["images"]) == 2
    assert len(calls) == 1
    clock["now"] = 10.0
    agent.heartbeat_once()
    assert len(calls) == 1  # inventory cached within inventory_interval
    clock["now"] = 40.0
    agent.heartbeat_once()
    assert len(calls) == 2

    native = agent_mod.Agent(
        "mac", "http://srv", "tok", backend="native", cache_root=str(cache),
        workspace_root=str(workspace), command_runner=lambda *a, **k: pytest.fail("docker"),
        clock=lambda: 0)
    native_inventory = native._collect_inventory()
    assert native_inventory["features"] == ["native"]
    assert native_inventory["images"] == []

    failing = agent_mod.Agent(
        "worker-d", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace),
        command_runner=lambda cmd, timeout=None, env=None: command_result(1),
        clock=lambda: 0)
    assert failing._collect_inventory()["images"] == []
    raising = agent_mod.Agent(
        "worker-e", "http://srv", "tok", cache_root=str(cache),
        workspace_root=str(workspace),
        command_runner=lambda cmd, timeout=None, env=None: (_ for _ in ()).throw(OSError("no docker")),
        clock=lambda: 0)
    assert raising._collect_inventory()["images"] == []
    monkeypatch.setattr(agent_mod.shutil, "disk_usage",
                        lambda path: (_ for _ in ()).throw(OSError("stat")))
    monkeypatch.setattr(agent_mod, "_dir_size",
                        lambda path: (_ for _ in ()).throw(OSError("walk")))
    fallback = failing._collect_inventory()
    assert fallback["disk_free_mb"] is None and fallback["cache_used_mb"] == 0
    monkeypatch.setattr(agent, "_collect_inventory",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    clock["now"] = 100.0
    agent.heartbeat_once()
    assert sent[-1]["inventory"] == {
        "agent_version": agent_mod.__version__, "features": ["docker", "install", "services"],
        "images": []}


def test_prune_derived_images_and_housekeep_hook(tmp_path):
    removed = []

    def command(cmd, timeout=None, env=None):
        if cmd[:2] == ["docker", "rmi"]:
            removed.append(cmd[2])
            return command_result(0 if "old" in cmd[2] else 1)
        return command_result(0, stdout=(
            "dispatch-deps:old|sha256:a|1MB|2025-01-01 00:00:00 +0000 UTC\n"
            "dispatch-deps:keep|sha256:b|1MB|2026-01-01 00:00:00 +0000 UTC\n"))

    agent = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command,
        deps_ttl_s=100, deps_max=1, clock=lambda: 0)
    agent._inventory = {"images": [
        {"name": "dispatch-deps:old", "derived": True, "created": 50},
        {"name": "dispatch-deps:old2", "derived": True, "created": 60},
        {"name": "dispatch-deps:keep", "derived": True, "created": 99},
    ]}
    assert agent.prune_derived_images(1000) == ["dispatch-deps:old", "dispatch-deps:old2"]
    assert removed == ["dispatch-deps:old", "dispatch-deps:old2", "dispatch-deps:keep"]
    assert agent._inventory is None

    # _inventory is collected when missing; TTL-pruned images are removed.
    agent._inventory = None
    assert agent.prune_derived_images(1000) == ["dispatch-deps:old"]
    # command exceptions are tolerated
    failing = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"),
        command_runner=lambda cmd, timeout=None, env=None: (_ for _ in ()).throw(OSError("rmi")),
        deps_ttl_s=0, deps_max=0)
    failing._inventory = {"images": [
        {"name": "dispatch-deps:x", "derived": True, "created": 1}]}
    assert failing.prune_derived_images(10) == []
    monkeypatch_fail = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), command_runner=command, deps_ttl_s=0, deps_max=0)
    monkeypatch_fail._collect_inventory = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    assert monkeypatch_fail.prune_derived_images(10) == []

    # Housekeep only calls the pruner while idle and respects the image interval.
    calls = []
    idle = agent_mod.Agent(
        "worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
        workspace_root=str(tmp_path / "ws"), ps=lambda: [], network_lister=lambda: [],
        network_remover=lambda name: None, killer=lambda name: True,
        image_pruner=lambda: False, deps_pruner=lambda now: calls.append(now) or ["dispatch-deps:x"])
    idle.running = {"busy"}
    assert idle.housekeep(now=100)["deps_pruned"] == []
    idle.running.clear()
    result = idle.housekeep(now=200)
    assert result["deps_pruned"] == ["dispatch-deps:x"] and calls == [200]
