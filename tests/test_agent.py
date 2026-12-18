import os
import io
import tarfile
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


def test_execute_collects_artifacts_before_finish(tmp_path):
    posts, uploads = [], []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None: 0)
    agent.post = lambda path, body, timeout=40: posts.append((path, body)) or {}
    agent.post_bytes = lambda path, data, timeout=120: uploads.append((path, data)) or {}
    workspace = tmp_path / "ws" / "bld-1"
    workspace.mkdir(parents=True)
    (workspace / "junit.xml").write_text("<testsuite tests='1'/>")
    lease_data = dict(lease(str(workspace)), artifact_patterns=["junit.xml"])
    assert agent.execute(lease_data) == 0
    assert uploads and uploads[0][0].endswith("/attempts/bld-1/artifact")
    with tarfile.open(fileobj=io.BytesIO(uploads[0][1]), mode="r:gz") as archive:
        assert archive.getnames() == ["junit.xml"]
    assert posts[-1][0].endswith("/finish")
    assert not workspace.exists()


def test_execute_artifact_failures_are_logged(tmp_path):
    posts, uploads = [], []
    agent = agent_mod.Agent("worker-c", "http://srv", "tok", cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None: 0)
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
                            runner=lambda cmd, on_line, timeout=None: (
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
                            runner=lambda cmd, on_line, timeout=None: (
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

    def runner(cmd, on_line, timeout=None):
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
                            runner=lambda cmd, on_line, timeout=None: 0)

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
                            killer=killed.append, image_pruner=lambda: images.append(1) or True)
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
                            sleep=sleeps.append)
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

    def runner(cmd, on_line, timeout=None):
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
    assert bundles and bundles[0][0].endswith("/artifact")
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
    assert "bld-1" not in agent.running
    agent.kill("missing")
    got = agent.housekeep(now=1000)
    assert got == {"swept": [], "pruned": [], "containers": [], "images": False}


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
    assert killed == ["dispatch-bld-9"] and not agent.running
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


def test_execute_forces_windows_inside_agent_root(tmp_path):
    seen = {}
    agent = agent_mod.Agent("worker-c", "http://srv", "tok",
                            cache_root=str(tmp_path / "cache"),
                            workspace_root=str(tmp_path / "ws"),
                            runner=lambda cmd, on_line, timeout=None: seen.setdefault(
                                "cmd", cmd) and 0)
    agent.post = lambda *a, **k: {}
    lease = {"job": "bld-1", "cmd": ["x"], "image": "img",
             "workspace": "/tmp/foreign/bld-1", "caches": [], "timeout_s": 5}
    agent.execute(lease)
    assert any(str(tmp_path / "ws" / "bld-1") in arg for arg in seen["cmd"])
