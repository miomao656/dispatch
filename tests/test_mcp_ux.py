"""MCP harness usability regressions: protocol era, wait budgets, hints and server-side queries."""
import io
import json
import threading
import time

import pytest

from dispatch import mcp


META = {"io.modelcontextprotocol/protocolVersion": mcp.PROTOCOL,
        "io.modelcontextprotocol/clientCapabilities": {}}
PLAN = {"cmd": ["x"], "image": "i", "where": "remote", "host": None, "timeout": 60,
        "caches": [], "artifacts": [], "needs": ["linux"], "cpus": None, "memory_mb": None}


def ok_http(record=None):
    def call(method, path, body=None):
        if record is not None:
            record.append((method, path, body))
        if method == "GET" and path == "/v1/hosts":
            return 200, {"hosts": [{"name": "worker-c"}]}
        return 200, {"id": "bld-1", "state": "running"}
    return call


def test_modern_mcp_discover_and_stateless_tools():
    http = ok_http()
    discover = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "server/discover",
                           "params": {"_meta": META}}, http)
    result = discover["result"]
    assert result["resultType"] == "complete"
    assert mcp.PROTOCOL in result["supportedVersions"]
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "dispatch"
    listed = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                         "params": {"_meta": META}}, http)["result"]
    assert listed["resultType"] == "complete" and listed["tools"]
    called = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                         "params": {"name": "hosts", "arguments": {}, "_meta": META}}, http)
    assert called["result"]["resultType"] == "complete"
    assert "worker-c" in called["result"]["content"][0]["text"]
    assert mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "initialize",
                       "params": {"_meta": META}}, http)["error"]["code"] == -32601
    unsupported = {"io.modelcontextprotocol/protocolVersion": "1999-01-01",
                   "io.modelcontextprotocol/clientCapabilities": {}}
    assert mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/list",
                       "params": {"_meta": unsupported}}, http)["error"]["code"] == -32022
    missing = {"io.modelcontextprotocol/protocolVersion": mcp.PROTOCOL}
    assert mcp.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/list",
                       "params": {"_meta": missing}}, http)["error"]["code"] == -32602
    assert mcp.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/list",
                       "params": {"_meta": META}}, http)["result"]["resultType"] == "complete"


def test_modern_cacheable_results_include_ttl_and_scope():
    http = ok_http()
    for method, key in (("tools/list", "tools"), ("resources/list", "resources"),
                        ("resources/templates/list", "resourceTemplates"),
                        ("prompts/list", "prompts")):
        result = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method,
                             "params": {"_meta": META}}, http)["result"]
        assert result[key] is not None
        assert result["ttlMs"] == 0 and result["cacheScope"] == "private"
    called = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "hosts", "arguments": {}, "_meta": META}}, http)
    assert "ttlMs" not in called["result"] and "cacheScope" not in called["result"]


def test_legacy_negotiation_and_resources():
    http = ok_http()
    init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2024-11-05"}}, http)["result"]
    assert init["protocolVersion"] == "2024-11-05"
    assert mcp.PROTOCOL not in mcp.LEGACY
    for method, key in (("resources/list", "resources"),
                        ("resources/templates/list", "resourceTemplates"),
                        ("prompts/list", "prompts")):
        assert mcp.handle({"jsonrpc": "2.0", "id": 2, "method": method}, http)["result"][key] == []
    assert mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "ping"}, http)["result"] == {}
    assert mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, http) is None


def test_wait_seconds_keys_and_compact_blocking_summary(monkeypatch):
    seen = {}

    def resolve(repo, **kwargs):
        return dict(PLAN)

    def run_job(http, repo, **kwargs):
        seen["kwargs"] = kwargs
        return {"id": "bld-1", "state": "queued", "logs": "HUGE LOG", "repo_path": "/tmp/r"}, 202

    monkeypatch.setattr(mcp.profiles, "resolve", resolve)
    monkeypatch.setattr(mcp.job_runner, "run_job", run_job)
    out = mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                   "wait": True, "wait_seconds": 2.5}, ok_http())
    payload = json.loads(out["content"][0]["text"])["job"]
    assert payload["id"] == "bld-1"
    assert payload["placement"] == "queue" and payload["cancellable"] is True
    assert payload["terminal"] is False and "queued_reason" in payload
    assert "HUGE LOG" not in out["content"][0]["text"]
    assert seen["kwargs"]["blocking"] is True and seen["kwargs"]["wait_seconds"] == 2.5
    with pytest.raises(ValueError, match="wait_seconds requires wait=true"):
        mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                 "wait_seconds": 1}, ok_http())
    with pytest.raises(ValueError, match="wait_seconds must be a non-negative number"):
        mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                 "wait": True, "wait_seconds": -1}, ok_http())


def test_mcp_wait_seconds_are_capped(monkeypatch):
    seen = []

    monkeypatch.setattr(mcp.profiles, "resolve", lambda repo, **kwargs: dict(PLAN))
    monkeypatch.setattr(
        mcp.job_runner, "run_job",
        lambda http, repo, **kwargs: (seen.append(kwargs) or
                                      ({"id": "bld-1", "state": "running"}, 202)))
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": True}, ok_http())
    assert seen[-1]["wait_seconds"] == mcp.MCP_WAIT_SECONDS_MAX
    mcp.call_tool("validate", {"repo_path": "/tmp/r", "wait": True,
                               "wait_seconds": 120}, ok_http())
    assert seen[-1]["wait_seconds"] == mcp.MCP_WAIT_SECONDS_MAX
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": True, "wait_seconds": 5}, ok_http())
    assert seen[-1]["wait_seconds"] == 5.0


def test_mcp_wait_avoids_implicit_local_fallback(monkeypatch):
    seen = []

    def resolve(repo, **kwargs):
        return dict(PLAN, where=kwargs.get("where") or "auto")

    monkeypatch.setattr(mcp.profiles, "resolve", resolve)
    monkeypatch.setattr(
        mcp.job_runner, "run_job",
        lambda http, repo, **kwargs: (seen.append(kwargs) or
                                      ({"id": "bld-1", "state": "queued"}, 202)))
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": True}, ok_http())
    assert seen[-1]["where"] == "remote"
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": False}, ok_http())
    assert seen[-1]["where"] == "auto"
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "where": "local", "wait": True}, ok_http())
    assert seen[-1]["where"] == "local"


def test_mcp_bounded_wait_returns_while_background_work_continues(monkeypatch):
    release = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(mcp.profiles, "resolve", lambda repo, **kwargs: dict(PLAN))

    def run_job(http, repo, **kwargs):
        kwargs["on_submitted"]({"id": "bld-bg", "state": "local", "host": None})
        release.wait(2)
        finished.set()
        return {"id": "bld-bg", "state": "done", "exit_code": 0}, 202

    monkeypatch.setattr(mcp.job_runner, "run_job", run_job)
    started = time.monotonic()
    out = mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                   "wait": True, "where": "local",
                                   "wait_seconds": 0.05}, ok_http())
    elapsed = time.monotonic() - started
    payload = json.loads(out["content"][0]["text"])["job"]
    assert payload["id"] == "bld-bg" and payload["state"] == "local"
    assert elapsed < 1.0 and not finished.is_set()
    release.set()
    assert finished.wait(1)


def test_mcp_bounded_wait_waits_for_slow_submit(monkeypatch):
    gate = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(mcp.profiles, "resolve", lambda repo, **kwargs: dict(PLAN))

    def run_job(http, repo, **kwargs):
        gate.wait(2)
        kwargs["on_submitted"]({"id": "bld-slow", "state": "pending_sync", "host": "w"})
        release.wait(2)
        return {"id": "bld-slow", "state": "ready"}, 202

    monkeypatch.setattr(mcp.job_runner, "run_job", run_job)
    threading.Timer(0.15, gate.set).start()
    out = mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                   "wait": True, "wait_seconds": 0.02}, ok_http())
    payload = json.loads(out["content"][0]["text"])["job"]
    assert payload["id"] == "bld-slow" and payload["state"] == "pending_sync"
    release.set()


def test_mcp_bounded_wait_returns_late_completion(monkeypatch):
    monkeypatch.setattr(mcp.profiles, "resolve", lambda repo, **kwargs: dict(PLAN))

    def slow_job(http, repo, **kwargs):
        time.sleep(0.1)
        return {"id": "bld-late", "state": "done", "exit_code": 0}, 202

    monkeypatch.setattr(mcp.job_runner, "run_job", slow_job)
    out = mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                   "wait": True, "wait_seconds": 0.02}, ok_http())
    payload = json.loads(out["content"][0]["text"])["job"]
    assert payload["id"] == "bld-late" and payload["state"] == "done"


def test_mcp_bounded_wait_propagates_errors(monkeypatch):
    monkeypatch.setattr(mcp.profiles, "resolve", lambda repo, **kwargs: dict(PLAN))

    def immediate_error(http, repo, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp.job_runner, "run_job", immediate_error)
    with pytest.raises(RuntimeError, match="boom"):
        mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                 "wait": True, "wait_seconds": 1}, ok_http())

    def delayed_error(http, repo, **kwargs):
        time.sleep(0.1)
        raise RuntimeError("late boom")

    monkeypatch.setattr(mcp.job_runner, "run_job", delayed_error)
    with pytest.raises(RuntimeError, match="late boom"):
        mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                 "wait": True, "wait_seconds": 0.02}, ok_http())


class _FakeStdin:
    def __init__(self, error=False):
        self.error = error
        self.data = ""

    def write(self, value):
        if self.error:
            raise BrokenPipeError("closed")
        self.data += value

    def close(self):
        pass


class _FakeStdout:
    def __init__(self, lines, before=None, error_after=False):
        self.lines = [line if isinstance(line, str) else json.dumps(line) + "\n"
                      for line in lines]
        self.before = before
        self.error_after = error_after
        self.closed = False

    def __iter__(self):
        if self.before is not None:
            self.before.wait(0.2)
        for line in self.lines:
            yield line
        if self.error_after:
            raise OSError("read failed")

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, lines, before=None, error_after=False, stdin_error=False):
        self.stdout = _FakeStdout(lines, before, error_after)
        self.stdin = _FakeStdin(error=stdin_error)
        self.waited = False

    def wait(self):
        self.waited = True
        return 0


def _patch_popen(monkeypatch, proc, calls=None):
    def popen(cmd, **kwargs):
        if calls is not None:
            calls.append((cmd, kwargs))
        return proc

    monkeypatch.setattr(mcp.subprocess, "Popen", popen)


def test_detached_wait_returns_result(monkeypatch):
    proc = _FakeProc([
        "{bad json\n",
        {"type": "noise"},
        {"type": "result", "job": {"id": "bld-r", "state": "done"}, "status": 202},
    ])
    calls = []
    _patch_popen(monkeypatch, proc, calls)
    result = mcp._run_detached("/repo", {"blocking": True, "cmd": ["x"]}, 1.0)
    assert result == ({"id": "bld-r", "state": "done"}, 202)
    assert calls[0][0] == [mcp.sys.executable, "-P", "-m", "dispatch.follow"]
    assert calls[0][1]["start_new_session"] is True
    assert json.loads(proc.stdin.data)["repo_path"] == "/repo"


def test_detached_wait_returns_submitted_on_timeout(monkeypatch):
    proc = _FakeProc([{"type": "submitted", "job": {"id": "bld-s", "state": "local"}}])
    _patch_popen(monkeypatch, proc)
    result = mcp._run_detached("/repo", {"blocking": True}, 0.05)
    assert result == ({"id": "bld-s", "state": "local"}, 202)


def test_detached_wait_waits_for_slow_submit(monkeypatch):
    gate = threading.Event()
    proc = _FakeProc(
        [{"type": "submitted", "job": {"id": "bld-l", "state": "queued"}}], before=gate)
    _patch_popen(monkeypatch, proc)
    threading.Timer(0.05, gate.set).start()
    result = mcp._run_detached("/repo", {"blocking": True}, 0.01)
    assert result == ({"id": "bld-l", "state": "queued"}, 202)


def test_detached_wait_propagates_error(monkeypatch):
    proc = _FakeProc([{"type": "error", "error": "boom"}])
    _patch_popen(monkeypatch, proc)
    with pytest.raises(RuntimeError, match="boom"):
        mcp._run_detached("/repo", {"blocking": True}, 1.0)


def test_detached_wait_eof_before_submit(monkeypatch):
    proc = _FakeProc([], error_after=True)
    _patch_popen(monkeypatch, proc)
    with pytest.raises(RuntimeError, match="exited before submitting"):
        mcp._run_detached("/repo", {"blocking": True}, 1.0)


def test_detached_wait_submit_timeout_and_late_eof(monkeypatch):
    monkeypatch.setattr(mcp, "DETACHED_SUBMIT_GRACE", 0.01)
    gate = threading.Event()
    proc = _FakeProc([{"type": "submitted", "job": {"id": "x"}}], before=gate)
    _patch_popen(monkeypatch, proc)
    with pytest.raises(RuntimeError, match="background submit timed out"):
        mcp._run_detached("/repo", {"blocking": True}, 0.01)


def test_detached_wait_zero_budget_and_late_events(monkeypatch):
    proc = _FakeProc([{"type": "submitted", "job": {"id": "bld-z", "state": "local"}}])
    _patch_popen(monkeypatch, proc)
    assert mcp._run_detached("/repo", {"blocking": True}, 0.0)[0]["id"] == "bld-z"

    monkeypatch.setattr(mcp, "DETACHED_SUBMIT_GRACE", 0.1)
    gate = threading.Event()
    proc2 = _FakeProc(
        [{"type": "result", "job": {"id": "bld-late", "state": "done"}, "status": 202}],
        before=gate)
    _patch_popen(monkeypatch, proc2)
    threading.Timer(0.02, gate.set).start()
    assert mcp._run_detached("/repo", {"blocking": True}, 0.005)[0]["id"] == "bld-late"

    gate2 = threading.Event()
    proc3 = _FakeProc([], before=gate2)
    _patch_popen(monkeypatch, proc3)
    threading.Timer(0.02, gate2.set).start()
    with pytest.raises(RuntimeError, match="exited before submitting"):
        mcp._run_detached("/repo", {"blocking": True}, 0.005)


def test_detached_wait_tolerates_closed_stdin(monkeypatch):
    proc = _FakeProc(
        [{"type": "result", "job": {"id": "bld-x"}, "status": 202}], stdin_error=True)
    _patch_popen(monkeypatch, proc)
    assert mcp._run_detached("/repo", {"blocking": True}, 1.0)[0]["id"] == "bld-x"


def test_run_bounded_selects_detached_runner(monkeypatch):
    seen = {}

    def fake_detached(repo, kwargs, wait):
        seen.update(repo=repo, kwargs=kwargs, wait=wait)
        return {"id": "bld-d"}, 202

    monkeypatch.setattr(mcp, "_run_detached", fake_detached)
    result = mcp._run_bounded(mcp._DEFAULT_RUN_JOB, (object(), "/repo"),
                              {"blocking": True}, 3.0)
    assert result == ({"id": "bld-d"}, 202)
    assert seen == {"repo": "/repo", "kwargs": {"blocking": True}, "wait": 3.0}


def test_summary_hints_and_mcp_error_flags():
    queued = mcp._job_summary({"id": "q", "state": "queued"})
    assert queued["placement"] == "queue" and queued["cancellable"] is True
    assert queued["terminal"] is False and "queued_reason" in queued
    cached = mcp._job_summary({"id": "d", "state": "done", "cache_hit": True})
    assert cached["placement"] == "cache" and cached["terminal"] is True
    assert cached["cancellable"] is False and cached["next"] == "logs"
    local = mcp._job_summary({"id": "l", "state": "local"})
    assert local["placement"] == "local" and local["cancellable"] is False
    sync = mcp._job_summary({"id": "s", "state": "pending_sync", "host": "worker-c"})
    assert sync["placement"] == "worker-c" and "queued_reason" in sync
    out = mcp.call_tool("jobs", {}, lambda *a: (503, {"error": "down"}))
    assert out.get("isError") is True
    assert mcp.call_tool("logs", {"job_id": "x"},
                         lambda *a: (404, {"error": "missing"})).get("isError") is True
    assert mcp.call_tool("status", {"job_id": "x"},
                         lambda *a: (404, {"error": "missing"})).get("isError") is True
    assert mcp.call_tool("hosts", {}, lambda *a: (503, {"error": "down"})).get("isError") is True


def test_jobs_queries_server_and_handles_total():
    paths = []

    def fake_http(method, path, body=None):
        paths.append((method, path))
        return 200, {"jobs": [{"id": "j", "repo": "r", "repo_path": "/work/r",
                               "state": "running", "created": 5, "host": "worker-c"}],
                     "total_matching": 7}

    from urllib.parse import parse_qs, urlsplit
    out = mcp.call_tool("jobs", {"limit": 1, "repo_path": "/work/r", "since": 3.5,
                                 "state": "running"}, fake_http)
    payload = json.loads(out["content"][0]["text"])
    assert payload["total_matching"] == 7 and payload["count"] == 1
    query = parse_qs(urlsplit(paths[0][1]).query)
    assert query["repo_path"] == ["/work/r"] and query["since"] == ["3.5"]
    assert query["limit"] == ["1"] and query["sort"] == ["created"]


def test_server_jobs_repo_path_filter_and_total(http_call, host):
    for index, (repo, repo_path, tree) in enumerate(
            (("alpha", "/work/alpha", "t-alpha"), ("alpha", "/work/other", "t-other"),
             ("beta", "/work/beta", "t-beta"))):
        code, job = http_call("POST", "/v1/jobs", {
            "repo": repo, "repo_path": repo_path, "cmd": ["true"],
            "image": "python:3.14-slim", "needs": ["linux"], "tree_id": tree})
        assert code == 202 and job["repo_path"] == repo_path
    status, body = http_call("GET", "/v1/jobs?repo_path=%2Fwork%2Falpha&limit=1&sort=created&order=desc")
    assert status == 200 and body["total_matching"] == 1 and len(body["jobs"]) == 1
    assert body["jobs"][0]["repo_path"] == "/work/alpha"
    status, body = http_call("GET", "/v1/jobs?repo=alpha&limit=1")
    assert status == 200 and body["total_matching"] == 2 and len(body["jobs"]) == 1
