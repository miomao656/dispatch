import io
import json
import base64
import os
import shlex
import shutil
import subprocess
import tarfile
import time
import urllib.error
from types import SimpleNamespace

import pytest

from dispatch import cli
from dispatch import runner as runner_mod


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        return self.replies.pop(0)


def run_args(**over):
    base = {"repo": "/tmp/repo", "image": "img", "host": None, "needs": "linux",
            "where": "auto", "timeout": 60, "cache": [], "cmd": ["pytest", "-q"],
            "artifact": [], "idempotency_key": None, "cpus": None, "memory_mb": None}
    base.update(over)
    return SimpleNamespace(**base)


def test_tree_id_is_stable(tmp_path):
    first = cli.tree_id(str(tmp_path))
    assert first == cli.tree_id(str(tmp_path)) and len(first) == 16


def test_tree_id_includes_staged_and_untracked_content(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo)] + list(args), check=True,
                       capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "a")
    (repo / "tracked.txt").write_text("one\n")
    git("add", "tracked.txt")
    git("commit", "-qm", "init")
    first = cli.tree_id(str(repo))
    (repo / "tracked.txt").write_text("two\n")
    staged_two = cli.tree_id(str(repo))
    git("add", "tracked.txt")
    assert cli.tree_id(str(repo)) != first
    (repo / "tracked.txt").write_text("three\n")
    git("add", "tracked.txt")
    assert cli.tree_id(str(repo)) != staged_two
    (repo / "untracked.txt").write_text("x")
    untracked_x = cli.tree_id(str(repo))
    (repo / "untracked.txt").write_text("yyyy")
    assert cli.tree_id(str(repo)) != untracked_x
    os.symlink("missing-target", repo / "dangling")
    assert cli.tree_id(str(repo)) != untracked_x  # unreadable untracked path is hashed safely
    (repo / "build").mkdir()
    (repo / "build" / "ignored.txt").write_text("build output")
    before_excluded = cli.tree_id(str(repo))
    (repo / "build" / "ignored.txt").write_text("changed")
    assert cli.tree_id(str(repo)) == before_excluded
    # Root coverage output is excluded, but a nested package with the same
    # name is ordinary source and must participate in the tree identity.
    (repo / "coverage").mkdir()
    (repo / "coverage" / "lcov.info").write_text("root output")
    root_coverage = cli.tree_id(str(repo))
    (repo / "coverage" / "lcov.info").write_text("changed output")
    assert cli.tree_id(str(repo)) == root_coverage
    nested = repo / "feature" / "workshifts" / "coverage"
    nested.mkdir(parents=True)
    (nested / "CoverageScreen.kt").write_text("one")
    nested_one = cli.tree_id(str(repo))
    (nested / "CoverageScreen.kt").write_text("two")
    assert cli.tree_id(str(repo)) != nested_one


def test_tree_id_hashes_ignored_nested_coverage_source(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo)] + list(args), check=True,
                       capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "a")
    (repo / ".gitignore").write_text("coverage/\n*.tmp\n")
    git("add", ".gitignore")
    git("commit", "-qm", "init")

    (repo / "coverage").mkdir()
    root_output = repo / "coverage" / "lcov.info"
    root_output.write_text("root v1")
    root_baseline = cli.tree_id(str(repo))
    root_output.write_text("root v2")
    assert cli.tree_id(str(repo)) == root_baseline

    nested = repo / "feature" / "coverage"
    nested.mkdir(parents=True)
    source = nested / "CoverageScreen.kt"
    source.write_text("one")
    one = cli.tree_id(str(repo))
    source.write_text("two")
    assert cli.tree_id(str(repo)) != one

    # Ignored scratch files outside excluded names are synced and therefore hashed.
    baseline = cli.tree_id(str(repo))
    (repo / "scratch.tmp").write_text("scratch")
    assert cli.tree_id(str(repo)) != baseline


def test_tracked_root_coverage_is_synced_and_hashed(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "coverage").mkdir()
    source = repo / "coverage" / "Source.kt"
    source.write_text("one")

    def git(*args):
        subprocess.run(["git", "-C", str(repo)] + list(args), check=True,
                       capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "a")
    (repo / ".gitignore").write_text("coverage/\n")
    git("add", ".gitignore")
    git("add", "-f", "coverage/Source.kt")
    git("commit", "-qm", "init")

    one = cli.tree_id(str(repo))
    source.write_text("two")
    assert cli.tree_id(str(repo)) != one
    assert "coverage/Source.kt" in runner_mod._sync_paths(str(repo))

    fake, calls = _fake_subprocess()
    real_run = runner_mod.subprocess.run

    def git_aware_fake(cmd, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "git":
            return real_run(cmd, **kwargs)
        return fake(cmd, **kwargs)

    monkeypatch.setattr(runner_mod.subprocess, "run", git_aware_fake)
    assert cli.sync_tree(str(repo), "worker-c", "/ws/job") == "123 B"
    rsync = next(c for c in calls if isinstance(c, list) and c[0] == "rsync")
    pairs = list(zip(rsync, rsync[1:]))
    assert ("--exclude", "/coverage") not in pairs


def test_shell_command_preserves_argv_boundaries():
    assert runner_mod.shell_command("echo hi") == "echo hi"
    assert runner_mod.shell_command(["echo"]) == "echo"
    argv = ["python3", "-c", "print('a b')"]
    assert shlex.split(runner_mod.shell_command(argv)) == argv


def test_http_json_success(monkeypatch):
    class Response:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda request, timeout: Response())
    assert cli.http_json("GET", "http://x/v1/status") == (200, {"ok": True})


def test_http_json_http_error(monkeypatch):
    def boom(request, timeout):
        raise urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b'{"error": "nope"}'))

    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)
    assert cli.http_json("GET", "http://x/v1/jobs/1") == (404, {"error": "nope"})


def test_doctor_reports_versions_and_stale_bridges(capsys):
    ps_output = "\n".join([
        "  123   100 Mon Jan  1 10:00:00 2024 /usr/bin/python -P -m dispatch.mcp",
        "  100     1 Mon Jan  1 09:00:00 2024 next-server (v16.5.1)",
        "  456     1 Tue Jan  2 10:00:00 2024 python /x/dispatch-mcp",
        "  789     1 Tue Jan  2 10:00:00 2024 python other.py",
        "  bad line",
        "  999     1 NotADate x y z python -m dispatch.mcp",
        "  xx      1 Mon Jan  1 10:00:00 2024 python -m dispatch.mcp",
    ])
    newest = time.mktime(time.strptime("2024-01-01 12:00:00", "%Y-%m-%d %H:%M:%S"))

    def old_hub(method, path):
        if (method, path) == ("GET", "/healthz"):
            return 200, {"version": "0.0.0"}
        assert (method, path) == ("GET", "/v1/hosts")
        return 200, {"hosts": []}

    report = cli.doctor_report(old_hub, ps_output=ps_output, newest_mtime=newest)
    assert report["hub_version"] == "0.0.0" and report["hub_matches"] is False
    assert [b["pid"] for b in report["bridges"]] == [123, 456]
    assert report["bridges"][0]["parent"] == "pi-web"
    assert report["bridges"][1]["parent"] == "unknown"
    assert cli._bridge_parent_label("/Applications/DeepSeek Harness.app/x") == "dsh"
    assert cli._bridge_parent_label("python -m dispatch.mcp") == "dispatch"
    assert cli._bridge_parent_label("") == "unknown"
    assert report["stale_bridges"] == [123] and report["ok"] is False
    assert cli.cmd_doctor(old_hub, ps_output=ps_output, newest_mtime=newest) == 1
    assert json.loads(capsys.readouterr().out)["stale_bridges"] == [123]

    def ok_hub(method, path):
        if path == "/v1/hosts":
            return 200, {"hosts": []}
        return 200, {"version": cli.__version__}

    assert cli.doctor_report(ok_hub, ps_output="", newest_mtime=newest)["ok"] is True
    assert cli.cmd_doctor(ok_hub, ps_output="", newest_mtime=newest) == 0
    capsys.readouterr()

    down = lambda method, path: (0, {"error": "down"})
    report = cli.doctor_report(down, ps_output="", newest_mtime=newest)
    assert report["error"] == "down" and report["ok"] is False
    weird = lambda method, path: (500, "boom")
    report = cli.doctor_report(weird, ps_output="", newest_mtime=newest)
    assert report["error"] == "hub unreachable" and report["ok"] is False


def test_doctor_defaults_and_ps_failure(monkeypatch):
    def ok_hub(method, path):
        if path == "/v1/hosts":
            return 200, {"hosts": []}
        return 200, {"version": cli.__version__}

    report = cli.doctor_report(ok_hub, package_dir=__import__("os").path.dirname(cli.__file__))
    assert report["hub_matches"] is True

    def boom(*args, **kwargs):
        raise OSError("no ps")

    monkeypatch.setattr(cli.subprocess, "run", boom)
    assert cli.doctor_report(ok_hub)["bridges"] == []


def test_doctor_flags_worker_versions_and_features(capsys):
    def hub(method, path):
        if path == "/healthz":
            return 200, {"version": cli.__version__}
        if path == "/v1/hosts":
            return 200, {"hosts": [
                {"name": "ok", "agent_version": cli.__version__,
                 "features": ["docker", "install"], "backend": "docker"},
                {"name": "old", "agent_version": "2.4.1",
                 "features": ["docker"], "backend": "docker"},
                {"name": "legacy", "backend": "docker"},
                {"name": "native", "agent_version": cli.__version__,
                 "features": "native", "backend": "native"},
                {"name": "missing-feature", "agent_version": cli.__version__,
                 "features": [], "backend": "docker"},
                "not-a-dict",
            ]}
        raise AssertionError((method, path))

    report = cli.doctor_report(hub, ps_output="", newest_mtime=0)
    assert report["ok"] is False
    assert [warning["host"] for warning in report["worker_warnings"]] == [
        "old", "legacy", "missing-feature"]
    assert report["worker_warnings"][0]["issues"] == [
        "agent 2.4.1 != hub %s" % cli.__version__,
        "missing install feature (upgrade worker to 2.5.0+)"]
    assert "agent version unknown" in report["worker_warnings"][1]["issues"][0]
    assert report["worker_warnings"][2]["issues"] == [
        "missing install feature (upgrade worker to 2.5.0+)"]
    # A malformed /v1/hosts response is tolerated without worker warnings.
    report = cli.doctor_report(
        lambda method, path: (200, {"version": cli.__version__}) if path == "/healthz"
        else (500, {"error": "no hosts"}), ps_output="", newest_mtime=0)
    assert report["ok"] is True and report["worker_warnings"] == []


def test_doctor_fix_terminates_stale_bridges(capsys, monkeypatch):
    stale_ps = "\n".join([
        "  123   100 Mon Jan  1 10:00:00 2024 /usr/bin/python -P -m dispatch.mcp",
        "  100     1 Mon Jan  1 09:00:00 2024 next-server (v16.5.1)",
    ])
    outputs = [stale_ps, ""]
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=outputs.pop(0)))
    killed = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    def hub(method, path):
        if path == "/healthz":
            return 200, {"version": cli.__version__}
        return 200, {"hosts": []}

    assert cli.cmd_doctor(hub, fix=True) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["fixed_bridges"] == [123]
    assert report["stale_bridges"] == [] and report["ok"] is True
    assert killed == [(123, cli.signal.SIGTERM)]

    # A failed kill leaves the report stale and exits non-zero.
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=stale_ps))
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: (_ for _ in ()).throw(OSError("gone")))
    assert cli.cmd_doctor(hub, fix=True) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["fixed_bridges"] == [] and report["stale_bridges"] == [123]


def _fake_subprocess(rsync=True, rsync_rc=0, tar_rc=0):
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[0] == "ssh":
            if any("command -v rsync" in str(part) for part in cmd):
                return SimpleNamespace(returncode=0 if rsync else 1)
            return SimpleNamespace(returncode=0)
        if isinstance(cmd, list) and cmd[0] == "rsync":
            return SimpleNamespace(returncode=rsync_rc,
                                   stdout="Total transferred file size: 123 B\n" if rsync_rc == 0 else "",
                                   stderr="rsync boom")
        return SimpleNamespace(returncode=tar_rc, stdout="", stderr="tar boom")

    return fake, calls


def test_sync_tree_with_rsync(monkeypatch):
    fake, calls = _fake_subprocess()
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree("/src", "worker-c", "/ws/job") == "123 B"
    rsync_calls = [c for c in calls if isinstance(c, list) and c[0] == "rsync"]
    assert rsync_calls and "--no-owner" in rsync_calls[0] and "--no-group" in rsync_calls[0]


def test_sync_tree_rsync_failure(monkeypatch):
    fake, _ = _fake_subprocess(rsync_rc=1)
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    with pytest.raises(RuntimeError):
        cli.sync_tree("/src", "worker-c", "/ws/job")


def test_sync_tree_tar_fallback(monkeypatch, tmp_path):
    (tmp_path / "file.txt").write_text("x")
    fake, calls = _fake_subprocess(rsync=False)
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree(str(tmp_path), "worker-c", "/ws/job") == "tar stream"
    tar_calls = [c for c in calls if isinstance(c, str) and c.startswith("tar")]
    assert tar_calls and "--no-same-owner" in tar_calls[0]


def test_sync_tree_tar_failure(monkeypatch, tmp_path):
    (tmp_path / "file.txt").write_text("x")
    fake, _ = _fake_subprocess(rsync=False, tar_rc=1)
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    with pytest.raises(RuntimeError):
        cli.sync_tree(str(tmp_path), "worker-c", "/ws/job")


def test_sync_tree_tar_sets_copyfile_disable(monkeypatch, tmp_path):
    (tmp_path / "file.txt").write_text("x")
    seen = {}

    def fake(cmd, **kwargs):
        if isinstance(cmd, str) and cmd.startswith("tar"):
            seen.update(kwargs)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=1 if "command -v rsync" in str(cmd) else 0)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree(str(tmp_path), "worker-c", "/ws/job") == "tar stream"
    assert seen["env"]["COPYFILE_DISABLE"] == "1"


def test_sync_tree_preserves_nested_coverage_source(monkeypatch, tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    (src / "a.txt").write_text("a")
    (src / "coverage").mkdir()
    (src / "coverage" / "root.txt").write_text("root")
    (src / "build").mkdir()
    (src / "build" / "out.txt").write_text("out")
    (src / "feature" / "coverage").mkdir(parents=True)
    (src / "feature" / "coverage" / "nested.kt").write_text("nested")

    fake, calls = _fake_subprocess()
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "123 B"
    rsync = next(c for c in calls if isinstance(c, list) and c[0] == "rsync")
    pairs = list(zip(rsync, rsync[1:]))
    assert ("--exclude", "/coverage") in pairs
    assert ("--exclude", "coverage") not in pairs
    assert ("--exclude", "build") in pairs

    seen = {}

    def tar_fake(cmd, **kwargs):
        seen.update(kwargs)
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=1 if "command -v rsync" in str(cmd) else 0)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", tar_fake)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "tar stream"
    members = seen["input"].split("\0")[:-1]
    assert "feature/coverage/nested.kt" in members
    assert "coverage/root.txt" not in members and "coverage" not in members
    assert "build/out.txt" not in members and "build" not in members


def test_sync_tree_includes_git_metadata_by_default_and_can_opt_out(monkeypatch, tmp_path):
    src = tmp_path / "repo"
    (src / ".git").mkdir(parents=True)
    (src / ".git" / "config").write_text("secret-ish")
    (src / ".gitignore").write_text("build/\n")
    (src / "main.py").write_text("print('hi')\n")

    fake, calls = _fake_subprocess()
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "123 B"
    rsync = next(c for c in calls if isinstance(c, list) and c[0] == "rsync")
    assert ("--exclude", ".git") not in list(zip(rsync, rsync[1:]))

    seen = {}

    def tar_fake(cmd, **kwargs):
        seen.update(kwargs)
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=1 if "command -v rsync" in str(cmd) else 0)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", tar_fake)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "tar stream"
    members = seen["input"].split("\0")[:-1]
    assert "main.py" in members and ".gitignore" in members
    assert ".git" in members and ".git/config" in members

    # Repos that do not need git metadata can still opt out.
    (src / ".dispatchignore").write_text(".git\n")
    fake, calls = _fake_subprocess()
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "123 B"
    rsync = next(c for c in calls if isinstance(c, list) and c[0] == "rsync")
    assert ("--exclude", ".git") in list(zip(rsync, rsync[1:]))

    seen = {}

    def opt_out_tar(cmd, **kwargs):
        seen.update(kwargs)
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=1 if "command -v rsync" in str(cmd) else 0)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", opt_out_tar)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "tar stream"
    members = seen["input"].split("\0")[:-1]
    assert ".git" not in members and ".git/config" not in members


def _make_linked_worktree(tmp_path):
    main = tmp_path / "main"
    main.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(main)] + list(args), check=True,
                       capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "a")
    (main / "a.txt").write_text("main\n")
    git("add", "a.txt")
    git("commit", "-qm", "init")
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "feature", str(wt))
    (wt / "a.txt").write_text("worktree\n")
    subprocess.run(["git", "-C", str(wt), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-qm", "worktree change"], check=True)
    return main, wt


def test_linked_worktree_gitdir_materialized_and_synced(monkeypatch, tmp_path):
    main, wt = _make_linked_worktree(tmp_path)
    stage = runner_mod._materialize_worktree_gitdir(str(wt))
    assert stage and os.path.isdir(os.path.join(stage, ".git"))
    gitdir = os.path.join(stage, ".git")
    assert not os.path.exists(os.path.join(gitdir, "commondir"))
    assert not os.path.exists(os.path.join(gitdir, "gitdir"))
    expected = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"],
                                       text=True).strip()
    actual = subprocess.check_output(
        ["git", "--git-dir=" + gitdir, "rev-parse", "HEAD"], text=True).strip()
    assert actual == expected
    files = subprocess.check_output(
        ["git", "--git-dir=" + gitdir, "ls-files"], text=True)
    assert "a.txt" in files
    subprocess.run(["git", "--git-dir=" + gitdir, "log", "--oneline", "-1"],
                   check=True, capture_output=True)
    shutil.rmtree(stage)

    fake, calls = _fake_subprocess()
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree(str(wt), "worker-c", "/ws/job") == "123 B"
    rsyncs = [c for c in calls if isinstance(c, list) and c[0] == "rsync"]
    assert len(rsyncs) == 2
    assert ("--exclude", "/.git") in list(zip(rsyncs[0], rsyncs[0][1:]))
    assert rsyncs[1][-2].endswith("/.git/") and rsyncs[1][-1] == "worker-c:/ws/job/.git/"
    ssh_calls = [c for c in calls if isinstance(c, list) and c[0] == "ssh"]
    assert any("rm -rf -- /ws/job/.git && mkdir -p /ws/job/.git" in str(c) for c in ssh_calls)

    seen = {"cmds": [], "inputs": []}

    def tar_fake(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=1 if "command -v rsync" in str(cmd) else 0)
        if isinstance(cmd, str) and cmd.startswith("tar"):
            seen["cmds"].append(cmd)
            if kwargs.get("input") is not None:
                seen["inputs"].append(kwargs["input"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", tar_fake)
    assert cli.sync_tree(str(wt), "worker-c", "/ws/job") == "tar stream"
    assert len(seen["cmds"]) == 2
    assert ".git | ssh worker-c" in seen["cmds"][1]
    source_members = seen["inputs"][0].split("\0")[:-1]
    assert "a.txt" in source_members and ".git" not in source_members


def test_materialize_worktree_gitdir_edge_cases(monkeypatch, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert runner_mod._materialize_worktree_gitdir(str(plain)) is None
    (plain / ".git").mkdir()
    assert runner_mod._materialize_worktree_gitdir(str(plain)) is None

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / ".git").write_text("not a gitdir\n")
    assert runner_mod._materialize_worktree_gitdir(str(bad)) is None

    missing = tmp_path / "missing"
    missing.mkdir()
    (missing / ".git").write_text("gitdir: ./nope\n")
    assert runner_mod._materialize_worktree_gitdir(str(missing)) is None

    unread = tmp_path / "unread"
    unread.mkdir()
    (unread / ".git").write_text("gitdir: ./whatever\n")
    real_open = open

    def deny(path, *args, **kwargs):
        if str(path).endswith(".git"):
            raise OSError("denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(runner_mod, "open", deny, raising=False)
    assert runner_mod._materialize_worktree_gitdir(str(unread)) is None
    monkeypatch.delattr(runner_mod, "open")

    synth = tmp_path / "synth"
    synth.mkdir()
    real_gitdir = synth / "realgit"
    real_gitdir.mkdir()
    (real_gitdir / "HEAD").write_text("ref: refs/heads/x\n")
    (synth / ".git").write_text("gitdir: realgit\n")
    stage = runner_mod._materialize_worktree_gitdir(str(synth))
    assert stage
    with open(os.path.join(stage, ".git", "HEAD")) as handle:
        assert handle.read() == "ref: refs/heads/x\n"
    assert not os.path.exists(os.path.join(stage, ".git", "commondir"))
    shutil.rmtree(stage)


def test_copy_git_entry_falls_back_to_copy(monkeypatch, tmp_path):
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    source.write_text("data")

    def boom(*args, **kwargs):
        raise OSError("hardlinks unavailable")

    monkeypatch.setattr(runner_mod.os, "link", boom)
    runner_mod._copy_git_entry(str(source), str(dest))
    assert dest.read_text() == "data"


def test_linked_worktree_git_metadata_sync_failures(monkeypatch, tmp_path):
    main, wt = _make_linked_worktree(tmp_path)

    def rsync_fail(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "rsync" and "worker-c:/ws/job/.git/" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="metadata rsync boom")
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if isinstance(cmd, list) and cmd[0] == "rsync":
            return SimpleNamespace(returncode=0,
                                   stdout="Total transferred file size: 1 B\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", rsync_fail)
    with pytest.raises(RuntimeError, match="metadata rsync boom"):
        cli.sync_tree(str(wt), "worker-c", "/ws/job")

    def tar_fail(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=1 if "command -v rsync" in str(cmd) else 0)
        if isinstance(cmd, str) and ".git | ssh" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="git tar boom")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", tar_fail)
    with pytest.raises(RuntimeError, match="git tar boom"):
        cli.sync_tree(str(wt), "worker-c", "/ws/job")


def test_dispatchignore_excludes_sync_tar_and_tree_id(monkeypatch, tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    (src / ".dispatchignore").write_text(
        "# local tool output\n\n.tool-debug/\ndocs/gen\n/root.tmp\n*.log\n")

    def git(*args):
        subprocess.run(["git", "-C", str(src)] + list(args), check=True,
                       capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "a")
    for rel, text in (
        ("keep.txt", "keep"), ("docs/keep.txt", "docs keep"),
        ("docs/gen/out.txt", "generated tracked"),
        (".tool-debug/state.bin", "tool state"), ("root.tmp", "root temp"),
        ("logs/a.log", "log line"),
    ):
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git("add", ".")
    git("commit", "-qm", "init")
    (src / "nested").mkdir()
    (src / "nested" / "root.tmp").write_text("nested keep")

    parts = set(runner_mod._sync_paths(str(src)))
    assert {"keep.txt", "docs/keep.txt", "nested/root.tmp", ".dispatchignore"} <= parts
    assert not {"docs/gen/out.txt", ".tool-debug/state.bin", "root.tmp", "logs/a.log"} & parts

    baseline = cli.tree_id(str(src))
    (src / "docs" / "gen" / "out.txt").write_text("changed generated tracked")
    assert cli.tree_id(str(src)) == baseline
    (src / ".tool-debug" / "state.bin").write_text("changed tool state")
    assert cli.tree_id(str(src)) == baseline
    (src / "nested" / "root.tmp").write_text("changed nested keep")
    changed_nested = cli.tree_id(str(src))
    assert changed_nested != baseline
    (src / "keep.txt").write_text("changed keep")
    assert cli.tree_id(str(src)) != changed_nested

    fake, calls = _fake_subprocess()
    monkeypatch.setattr(runner_mod.subprocess, "run", fake)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "123 B"
    rsync = next(c for c in calls if isinstance(c, list) and c[0] == "rsync")
    pairs = list(zip(rsync, rsync[1:]))
    for expected in (("--exclude", ".tool-debug"), ("--exclude", "/docs/gen"),
                     ("--exclude", "/root.tmp"), ("--exclude", "*.log")):
        assert expected in pairs, expected

    seen = {}

    def tar_fake(cmd, **kwargs):
        seen.update(kwargs)
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=1 if "command -v rsync" in str(cmd) else 0)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_mod.subprocess, "run", tar_fake)
    assert cli.sync_tree(str(src), "worker-c", "/ws/job") == "tar stream"
    members = seen["input"].split("\0")[:-1]
    assert "keep.txt" in members and "nested/root.tmp" in members
    assert not any(member.startswith(("docs/gen/", ".tool-debug/", "logs/"))
                   or member == "root.tmp" for member in members)


@pytest.mark.skipif(not shutil.which("tar"), reason="tar is not installed")
def test_tar_member_list_roundtrip_preserves_nested_coverage(tmp_path):
    src = tmp_path / "src"
    (src / "coverage").mkdir(parents=True)
    (src / "coverage" / "root.txt").write_text("root")
    (src / "feature" / "coverage").mkdir(parents=True)
    (src / "feature" / "coverage" / "nested.kt").write_text("nested")
    (src / "build").mkdir()
    (src / "build" / "out.txt").write_text("out")
    members = runner_mod._sync_paths(str(src))
    archive = tmp_path / "out.tar"
    env = dict(os.environ, COPYFILE_DISABLE="1")
    created = subprocess.run(
        ["tar", "-C", str(src), "-cf", str(archive), "--null", "--no-recursion", "-T", "-"],
        input="".join(name + "\0" for name in members), text=True,
        capture_output=True, env=env)
    assert created.returncode == 0, created.stderr
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    subprocess.run(["tar", "--no-same-owner", "-xf", str(archive), "-C", str(extracted)],
                   check=True, env=env)
    assert (extracted / "feature" / "coverage" / "nested.kt").read_text() == "nested"
    assert not (extracted / "coverage").exists()
    assert not (extracted / "build").exists()


def test_run_cache_hit_returns_cached_result():
    client = FakeClient([(202, {"id": "bld-1", "cache_hit": True, "exit_code": 0,
                                "state": "done", "logs": "51 passed"})])
    assert cli.cmd_run(run_args(), client) == 0


def test_run_local_job_reports_result():
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "done", "exit_code": 0,
                                "cache_hit": False, "attempts": 0, "logs": ""})])
    local = lambda cmd, cwd=None: SimpleNamespace(returncode=0)
    assert cli.cmd_run(run_args(needs="darwin"), client, local_runner=local) == 0
    assert any(path.endswith("/local-result") for _, path, _ in client.calls)


def test_run_local_failure_exit_code():
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "failed", "exit_code": 1,
                                "cache_hit": False, "attempts": 0, "logs": ""})])
    local = lambda cmd, cwd=None: SimpleNamespace(returncode=1)
    assert cli.cmd_run(run_args(), client, local_runner=local) == 1


def test_run_remote_job_syncs_then_waits(monkeypatch):
    client = FakeClient([(202, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                                "workspace": "/ws/bld-1", "cache_hit": False}),
                         (200, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                                "workspace": "/ws/bld-1"}),
                         (200, {})])
    monkeypatch.setattr(cli, "sync_tree", lambda src, host, ws: "rsync")
    monkeypatch.setattr(cli, "_wait", lambda client_, job_id, timeout: {
        "id": job_id, "state": "done", "exit_code": 0, "cache_hit": False,
        "attempts": 0, "logs": "ok"})
    assert cli.cmd_run(run_args(), client) == 0
    assert client.calls[2][1].endswith("/ready")


def test_run_passes_host_constraint_and_syncs_to_placed_host(monkeypatch):
    client = FakeClient([(202, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                                "workspace": "/ws/bld-1", "cache_hit": False}),
                         (200, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                                "workspace": "/ws/bld-1"}),
                         (200, {})])
    seen = {}
    monkeypatch.setattr(cli, "sync_tree",
                        lambda src, host, ws: seen.update(host=host, ws=ws) or "rsync")
    monkeypatch.setattr(cli, "_wait", lambda client_, job_id, timeout: {
        "id": job_id, "state": "done", "exit_code": 0, "cache_hit": False,
        "attempts": 0, "logs": "ok"})
    assert cli.cmd_run(run_args(host="worker-c"), client) == 0
    assert client.calls[0][2]["host"] == "worker-c"
    assert seen == {"host": "worker-c", "ws": "/ws/bld-1"}


def test_run_uses_host_ssh_target_for_sync(monkeypatch):
    client = FakeClient([(202, {"id": "bld-1", "state": "pending_sync", "host": "worker-b",
                                "ssh_host": "user@worker-b.example.ts.net",
                                "workspace": "/ws/bld-1", "cache_hit": False}),
                         (200, {"id": "bld-1", "state": "pending_sync", "host": "worker-b",
                                "ssh_host": "user@worker-b.example.ts.net",
                                "workspace": "/ws/bld-1"}),
                         (200, {})])
    seen = {}
    monkeypatch.setattr(cli, "sync_tree",
                        lambda src, host, ws: seen.update(host=host, ws=ws) or "rsync")
    monkeypatch.setattr(cli, "_wait", lambda client_, job_id, timeout: {
        "id": job_id, "state": "done", "exit_code": 0, "cache_hit": False,
        "attempts": 0, "logs": "ok"})
    assert cli.cmd_run(run_args(host="worker-b"), client) == 0
    assert seen == {"host": "user@worker-b.example.ts.net", "ws": "/ws/bld-1"}


def test_run_passes_new_job_options():
    client = FakeClient([(202, {"id": "bld-1", "state": "done", "cache_hit": False,
                                "exit_code": 0})])
    job, status = runner_mod.run_job(
        client, "/tmp/r", ["x"], "img", artifacts=["junit.xml"],
        idempotency_key="key", cpus=1.5, memory_mb=512)
    assert status == 202 and job["id"] == "bld-1"
    spec = client.calls[0][2]
    assert spec["artifacts"] == ["junit.xml"] and spec["idempotency_key"] == "key"
    assert spec["cpus"] == 1.5 and spec["memory_mb"] == 512


def test_run_cli_env_flag_and_validation():
    client = FakeClient([(202, {"id": "bld-1", "state": "done", "cache_hit": False,
                                "exit_code": 0})])
    assert cli.cmd_run(run_args(env=["A=one", "B=two"]), client) == 0
    assert client.calls[0][2]["env"] == {"A": "one", "B": "two"}
    with pytest.raises(ValueError, match="KEY=VALUE"):
        cli.cmd_run(run_args(env=["missing"]), client)
    with pytest.raises(ValueError):
        cli.cmd_run(run_args(env=["BAD-NAME=value"]), client)


def test_run_cli_service_flag_forwarding_and_validation():
    client = FakeClient([(202, {"id": "bld-1", "state": "done", "cache_hit": False,
                                "exit_code": 0})])
    first = {"name": "db", "image": "postgres:18", "ready": "pg_isready"}
    second = {"name": "cache", "image": "redis:7", "ready": ["redis-cli", "ping"]}
    assert cli.cmd_run(run_args(service=[json.dumps(first), json.dumps(second)]), client) == 0
    services = client.calls[0][2]["services"]
    assert [service["name"] for service in services] == ["db", "cache"]
    assert services[0]["env"] == {} and services[1]["ready"] == ["redis-cli", "ping"]
    for entry in ("not-json", "[]", json.dumps({"name": "Bad", "image": "i", "ready": "x"})):
        with pytest.raises(ValueError, match="--service|invalid --service"):
            cli.cmd_run(run_args(service=[entry]), client)


def test_run_cli_install_flag_forwarding_and_validation():
    client = FakeClient([(202, {"id": "bld-1", "state": "done", "cache_hit": False,
                                "exit_code": 0})])
    assert cli.cmd_run(
        run_args(install=["apt-get update", "apt-get install -y jq"]), client) == 0
    assert client.calls[0][2]["install"] == [
        "apt-get update", "apt-get install -y jq"]
    with pytest.raises(ValueError):
        cli.cmd_run(run_args(install=[""]), client)


def test_run_local_job_timeout_reports_124(monkeypatch):
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "done", "exit_code": 124,
                                "cache_hit": False, "attempts": 0, "logs": ""})])

    def boom(*args, **kwargs):
        raise runner_mod.subprocess.TimeoutExpired(["sh"], 1)

    monkeypatch.setattr(runner_mod, "_local_shell", boom)
    job, status = runner_mod.run_job(client, "/tmp/r", ["x"], "img", timeout=1)
    assert status == 202 and job["exit_code"] == 124
    body = client.calls[1][2]
    assert body["exit"] == 124 and "timed out" in body["logs"]


def test_run_local_busy_reports_124(monkeypatch):
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "done", "exit_code": 124,
                                "cache_hit": False, "attempts": 0, "logs": ""})])
    monkeypatch.setattr(runner_mod, "_acquire_local_slot", lambda timeout: None)
    job, status = runner_mod.run_job(client, "/tmp/r", ["x"], "img", timeout=1)
    assert status == 202 and job["exit_code"] == 124
    body = client.calls[1][2]
    assert body["exit"] == 124 and "local fallback busy" in body["logs"]


def test_local_slots_cap_concurrency(monkeypatch, tmp_path):
    monkeypatch.setenv("DISPATCH_LOCAL_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("DISPATCH_LOCAL_SLOTS", "1")
    first = runner_mod._acquire_local_slot(0.01)
    assert first is not None
    assert runner_mod._acquire_local_slot(0.01) is None
    runner_mod._release_local_slot(first)
    second = runner_mod._acquire_local_slot(0.01)
    assert second is not None
    runner_mod._release_local_slot(second)
    monkeypatch.setenv("DISPATCH_LOCAL_SLOTS", "not-a-number")
    third = runner_mod._acquire_local_slot(0.01)
    assert third is not None
    runner_mod._release_local_slot(third)


def test_run_local_job_uploads_artifacts(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "junit.xml").write_text("<testsuite tests='1'/>")
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "done", "exit_code": 0,
                                "cache_hit": False, "attempts": 0, "logs": ""})])
    local = lambda cmd, cwd=None: SimpleNamespace(returncode=0)
    job, status = runner_mod.run_job(client, str(repo), ["x"], "img",
                                     artifacts=["junit.xml"], local_runner=local)
    assert status == 202 and job["state"] == "done"
    artifact_call = [call for call in client.calls if call[1].endswith("/local-artifact")]
    assert len(artifact_call) == 1
    raw = base64.b64decode(artifact_call[0][2]["data"])
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        assert archive.getnames() == ["junit.xml"]
    assert artifact_call[0][2]["generation"] == 1
    result_call = [call for call in client.calls if call[1].endswith("/local-result")]
    assert result_call[0][2]["generation"] == 1


def test_run_local_job_forwards_attempt_generation(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    client = FakeClient([
        (202, {"id": "bld-gen", "state": "local", "generation": 3,
               "cache_hit": False}),
        (200, {}),
        (200, {"id": "bld-gen", "state": "done", "generation": 3,
               "cache_hit": False, "attempts": 0, "logs": ""}),
    ])
    local = lambda cmd, cwd=None: SimpleNamespace(returncode=0)
    job, status = runner_mod.run_job(client, str(repo), ["x"], "img", local_runner=local)
    assert status == 202 and job["state"] == "done"
    result_call = [call for call in client.calls if call[1].endswith("/local-result")]
    assert result_call[0][2]["generation"] == 3


def test_run_local_job_artifact_failure_is_logged(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "done", "exit_code": 0,
                                "cache_hit": False, "attempts": 0, "logs": ""})])
    local = lambda cmd, cwd=None: SimpleNamespace(returncode=0)
    runner_mod.run_job(client, str(repo), ["x"], "img", artifacts=["/abs"],
                       local_runner=local)
    body = client.calls[1][2]
    assert "local artifact failed" in body["logs"]


def test_run_follows_requeued_job_to_new_worker(monkeypatch):
    client = FakeClient([(202, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                                "workspace": "/ws/worker-c", "cache_hit": False}),
                         (200, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
                                "workspace": "/ws/worker-c"}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "pending_sync", "host": "worker-a",
                                "ssh_host": "user@worker-a",
                                "workspace": "/ws/worker-a"}),
                         (200, {})])
    syncs, waits = [], []
    responses = [
        {"id": "bld-1", "state": "pending_sync", "host": "worker-a",
         "ssh_host": "user@worker-a", "workspace": "/ws/worker-a"},
        {"id": "bld-1", "state": "done", "exit_code": 0, "cache_hit": False,
         "attempts": 1, "logs": "ok"},
    ]

    def wait(client_, job_id, timeout):
        waits.append((client_, job_id, timeout))
        return responses.pop(0)

    job, status = runner_mod.run_job(
        client, "/tmp/r", ["x"], "img",
        sync=lambda src, host, ws: syncs.append((host, ws)) or "rsync",
        wait=wait, tree=lambda repo: "tree")
    assert status == 202 and job["state"] == "done"
    assert syncs == [("worker-c", "/ws/worker-c"), ("user@worker-a", "/ws/worker-a")]
    assert len(waits) == 2
    assert sum(call[1].endswith("/ready") for call in client.calls) == 2


def test_sync_job_lock_serializes_and_times_out(monkeypatch, tmp_path):
    monkeypatch.setenv("DISPATCH_SYNC_LOCK_DIR", str(tmp_path))
    with runner_mod.sync_job_lock("bld-lock", timeout=0.05, poll=0.01):
        with pytest.raises(TimeoutError, match="sync lock"):
            with runner_mod.sync_job_lock("bld-lock", timeout=0.02, poll=0.005):
                pass
        with runner_mod.sync_job_lock("bld-other", timeout=0.05, poll=0.01):
            pass
    with runner_mod.sync_job_lock("bld-lock", timeout=0.05, poll=0.01):
        pass


def test_run_skips_sync_when_another_client_already_marked_ready():
    client = FakeClient([
        (202, {"id": "bld-1", "state": "pending_sync", "host": "worker-c",
               "workspace": "/ws/bld-1", "cache_hit": False}),
        (200, {"id": "bld-1", "state": "running", "host": "worker-c",
               "workspace": "/ws/bld-1"}),
        (200, {"id": "bld-1", "state": "done", "exit_code": 0, "cache_hit": False,
               "attempts": 0, "logs": "ok"}),
    ])
    syncs = []
    job, status = runner_mod.run_job(
        client, "/tmp/r", ["x"], "img",
        sync=lambda *a: syncs.append(a), tree=lambda repo: "t")
    assert status == 202 and job["state"] == "done"
    assert syncs == []
    assert not any(call[1].endswith("/ready") for call in client.calls)


def test_wait_job_stops_on_requeue_or_local():
    jobs = [{"state": "running"}, {"state": "pending_sync"}, {"state": "local"}]
    clock = {"now": 0.0}
    seen = []

    calls = {"n": 0}

    def fake_http(method, path):
        state = jobs[min(calls["n"], len(jobs) - 1)]["state"]
        calls["n"] += 1
        seen.append(state)
        return 200, {"state": state}

    def tick(seconds):
        clock["now"] += seconds

    # First poll is "running"; it sleeps, then returns the requeue state.
    assert runner_mod.wait_job(fake_http, "bld-1", 10, interval=1,
                               sleep=tick, clock=lambda: clock["now"])["state"] == "pending_sync"
    assert seen == ["running", "pending_sync"]
    assert runner_mod.wait_job(fake_http, "bld-1", 10, interval=1,
                               sleep=tick, clock=lambda: clock["now"])["state"] == "local"


def test_run_job_returns_when_overall_deadline_expires():
    client = FakeClient([(202, {"id": "bld-1", "state": "running", "host": "worker-c",
                                "cache_hit": False})])
    ticks = iter([0.0, 1000.0])
    job, status = runner_mod.run_job(
        client, "/tmp/r", ["x"], "img", timeout=1, tree=lambda repo: "t",
        clock=lambda: next(ticks))
    assert status == 202 and job["state"] == "running"
    assert job["_placement"] == "worker-c"


def test_cmd_run_exit_status_and_local_placement(capsys):
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "done", "exit_code": 0,
                                "cache_hit": False, "attempts": 0, "logs": ""})])
    assert cli.cmd_run(run_args(needs="darwin"), client,
                       local_runner=lambda cmd, cwd=None: SimpleNamespace(returncode=0)) == 0
    assert "placement=local" in capsys.readouterr().out
    for state, code in (("failed", None), ("cancelled", None), ("failed", 7)):
        job = {"id": "bld-x", "state": state, "exit_code": code, "cache_hit": False,
               "attempts": 1, "logs": ""}
        rc = cli.cmd_run(run_args(), None, run_job_fn=lambda *a, **k: (job, 202))
        assert rc == (7 if code == 7 else 1)


def test_run_rejected_submission_returns_2(capsys):
    client = FakeClient([(400, {"error": "nope"})])
    assert cli.cmd_run(run_args(), client) == 2
    assert "nope" in capsys.readouterr().err


def test_main_dispatches_simple_commands(capsys):
    client = FakeClient([
        (200, {"id": "bld-1", "state": "done", "logs": "log text"}),
        (200, {"id": "bld-1", "state": "done", "logs": "log text"}),
        (200, {"state": "cancelled"}),
        (409, {"error": "job already done"}),
        (200, {"state": "queued"}),
        (200, {"status": "draining"}),
        (200, {"status": "ready"}),
        (200, {"hosts": [{"name": "worker-c"}]}),
        (201, {"name": "worker-a", "token": "tok"}),
        (409, {"error": "exists"}),
    ])
    assert cli.main(["status", "bld-1"], client=client) == 0
    assert cli.main(["logs", "bld-1"], client=client) == 0
    assert cli.main(["cancel", "bld-1"], client=client) == 0
    assert cli.main(["cancel", "bld-1"], client=client) == 1
    assert cli.main(["retry", "bld-1"], client=client) == 0
    assert cli.main(["drain", "worker-c"], client=client) == 0
    assert cli.main(["undrain", "worker-c"], client=client) == 0
    assert cli.main(["hosts"], client=client) == 0
    assert cli.main(["host-add", "worker-a", "--slots", "2"], client=client) == 0
    assert cli.main(["host-add", "worker-a"], client=client) == 1
    assert "log text" in capsys.readouterr().out


def test_main_run_delegates(monkeypatch):
    monkeypatch.setattr(cli, "cmd_run", lambda args, client, runner=None: 7)
    assert cli.main(["run", "--repo", "/r", "--image", "i", "--", "pytest"], client=lambda *a: None) == 7


def test_local_job_uses_shell_for_parity(monkeypatch):
    seen = {}
    client = FakeClient([(202, {"id": "bld-1", "state": "local", "cache_hit": False}),
                         (200, {}),
                         (200, {"id": "bld-1", "state": "done", "exit_code": 0,
                                "cache_hit": False, "attempts": 0, "logs": ""})])

    def fake_run(cmd, cwd=None, timeout=None):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner_mod.subprocess, "run", fake_run)
    cli.cmd_run(run_args(), client)
    assert seen["cmd"] == ["sh", "-c", "pytest -q"]


def test_http_json_returns_text_for_non_json(monkeypatch):
    class Response:
        status = 200

        def read(self):
            return b"dispatch_jobs{state=\"done\"} 1\n"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda request, timeout: Response())
    status, payload = cli.http_json("GET", "http://x/v1/metrics")
    assert status == 200 and "dispatch_jobs" in payload


def test_http_json_handles_network_and_non_json_errors(monkeypatch):
    def unreachable(request, timeout):
        raise urllib.error.URLError("hub down")

    monkeypatch.setattr(cli.urllib.request, "urlopen", unreachable)
    assert cli.http_json("GET", "http://x") == (0, {"error": "manager unreachable: hub down"})

    def empty_error(request, timeout):
        raise urllib.error.HTTPError("u", 500, "err", {}, io.BytesIO(b""))

    monkeypatch.setattr(cli.urllib.request, "urlopen", empty_error)
    assert cli.http_json("GET", "http://x") == (500, {})

    def text_error(request, timeout):
        raise urllib.error.HTTPError("u", 502, "err", {}, io.BytesIO(b"bad gateway"))

    monkeypatch.setattr(cli.urllib.request, "urlopen", text_error)
    assert cli.http_json("GET", "http://x") == (502, {"error": "bad gateway"})


def test_main_host_admin_and_monitoring(capsys):
    client = FakeClient([
        (200, {"jobs": [{"id": "bld-1"}]}),
        (200, "dispatch_jobs{state=\"done\"} 1"),
        (200, {"name": "worker-c", "token": "new-token"}),
        (200, {"ok": True, "removed": "worker-c"}),
    ])
    assert cli.main(["jobs"], client=client) == 0
    assert cli.main(["metrics"], client=client) == 0
    assert cli.main(["host-rotate", "worker-c"], client=client) == 0
    assert cli.main(["host-remove", "worker-c"], client=client) == 0
    out = capsys.readouterr().out
    assert "bld-1" in out and "dispatch_jobs" in out and "new-token" in out


def test_http_json_handles_empty_body(monkeypatch):
    class Response:
        status = 204

        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda request, timeout: Response())
    assert cli.http_json("DELETE", "http://x/v1/jobs/1") == (204, {})


def test_ack_cancel_command(capsys):
    client = FakeClient([(200, {"state": "cancelled"})])
    assert cli.main(["ack-cancel", "bld-1"], client=client) == 0
    assert client.calls == [("POST", "/v1/jobs/bld-1/ack-cancel", {})]
    assert "cancelled" in capsys.readouterr().out
    failure = FakeClient([(409, {"error": "worker is still live"})])
    assert cli.main(["ack-cancel", "bld-1"], client=failure) == 1
    assert "still live" in capsys.readouterr().out
