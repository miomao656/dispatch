import io
import json

import pytest

from dispatch import mcp


def ok_http(record=None):
    def call(method, path, body=None):
        if record is not None:
            record.append((method, path, body))
        if method == "GET" and path == "/v1/hosts":
            return 200, {"hosts": [{"name": "worker-c"}]}
        return 200, {"job": {"id": "bld-1", "state": "running"}}
    return call


def test_initialize_notification_ping_and_unknown():
    http = ok_http()
    init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, http)
    assert init["result"]["protocolVersion"] == mcp.PROTOCOL
    assert "tools" in init["result"]["capabilities"]
    assert "validate(repo_path)" in init["result"]["instructions"]
    assert "remote" in init["result"]["instructions"]
    assert mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, http) is None
    assert mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"}, http)["result"] == {}
    error = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"}, http)
    assert error["error"]["code"] == -32601


def test_tools_list_exposes_the_tools():
    listed = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ok_http())
    names = [tool["name"] for tool in listed["result"]["tools"]]
    assert names == ["submit", "validate", "explain", "status", "cancel", "retry", "hosts", "images"]
    submit = next(t for t in listed["result"]["tools"] if t["name"] == "submit")
    assert submit["inputSchema"]["required"] == ["repo_path"]
    assert "wait" in submit["inputSchema"]["properties"]


def test_tools_call_routes_to_api():
    record = []
    http = ok_http(record)
    assert "bld-1" in mcp.call_tool("submit",
                                    {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i"},
                                    http)["content"][0]["text"]
    assert record[-1][:2] == ("POST", "/v1/jobs")
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "artifacts": ["junit.xml"], "idempotency_key": "k",
                             "cpus": 1.5, "memory_mb": 256}, http)
    spec = record[-1][2]
    assert spec["artifacts"] == ["junit.xml"] and spec["idempotency_key"] == "k"
    assert spec["cpus"] == 1.5 and spec["memory_mb"] == 256
    mcp.call_tool("status", {"job_id": "bld-1"}, http)
    assert record[-1][:2] == ("GET", "/v1/jobs/bld-1")
    mcp.call_tool("cancel", {"job_id": "bld-1"}, http)
    assert record[-1][:2] == ("DELETE", "/v1/jobs/bld-1")
    mcp.call_tool("retry", {"job_id": "bld-1"}, http)
    assert record[-1][:2] == ("POST", "/v1/jobs/bld-1/retry")
    hosts = mcp.call_tool("hosts", {}, http)
    assert "worker-c" in hosts["content"][0]["text"]
    images = mcp.call_tool("images", {}, http)
    assert "engine-ci:1.100.1" in images["content"][0]["text"]


def test_validate_defaults_async_and_submit_wait_false(monkeypatch):
    seen = {}

    def resolve(repo, **kwargs):
        seen["resolve"] = (repo, kwargs)
        return {"cmd": ["cargo", "test"], "image": "engine-ci:1.100.1",
                "where": "remote", "host": None, "timeout": 1800,
                "caches": [], "artifacts": [], "needs": ["linux"],
                "cpus": None, "memory_mb": None}

    def run_job(http, repo, **kwargs):
        seen["run"] = (repo, kwargs)
        return {"id": "bld-1", "state": "queued"}, 202

    monkeypatch.setattr(mcp.profiles, "resolve", resolve)
    monkeypatch.setattr(mcp.job_runner, "run_job", run_job)
    out = mcp.call_tool("validate", {"repo_path": "/tmp/r"}, ok_http())
    assert json.loads(out["content"][0]["text"])["job"]["id"] == "bld-1"
    assert seen["resolve"][1]["default_where"] == "remote"
    assert seen["resolve"][1]["default_timeout"] == 1800
    assert seen["resolve"][1]["default_needs"] == ["linux"]
    assert seen["run"][1]["blocking"] is False
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": False}, ok_http())
    assert seen["run"][1]["blocking"] is False
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": True}, ok_http())
    assert seen["run"][1]["blocking"] is True
    with pytest.raises(ValueError, match="wait must be a boolean"):
        mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                                 "wait": "yes"}, ok_http())


def test_tool_output_hides_internal_fields(monkeypatch):
    monkeypatch.setattr(mcp.job_runner, "run_job",
                        lambda *a, **k: ({"id": "bld-1", "_placement": "local"}, 202))
    out = mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i"},
                        ok_http())
    payload = json.loads(out["content"][0]["text"])
    assert payload["job"] == {"id": "bld-1"}
    assert mcp._job_payload("raw") == "raw"


def test_unknown_tool_is_an_invalid_params_error():
    response = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "nope", "arguments": {}}}, ok_http())
    assert response["error"]["code"] == -32602
    with pytest.raises(ValueError):
        mcp.call_tool("nope", {}, ok_http())


def test_serve_reads_lines_and_skips_noise():
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    ]
    raw = "\n".join(json.dumps(r) for r in requests) + "\n\nnot-json\n"
    stdout = io.StringIO()
    mcp.serve(io.StringIO(raw), stdout, http=ok_http())
    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(lines) == 3
    assert lines[0]["result"]["protocolVersion"] == mcp.PROTOCOL


def test_resource_and_prompt_listing_is_empty_but_valid():
    for method, key in (("resources/list", "resources"),
                        ("resources/templates/list", "resourceTemplates"),
                        ("prompts/list", "prompts")):
        reply = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method}, ok_http())
        assert reply["result"][key] == []


def test_malformed_tool_arguments_are_invalid_params():
    for name, arguments in (("submit", {}), ("validate", {}), ("explain", {}), ("status", {}),
                            ("cancel", {}), ("retry", {}), ("hosts", []),
                            ("images", [])):
        response = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}},
                              ok_http())
        assert response["error"]["code"] == -32602, (name, arguments)
    with pytest.raises(ValueError):
        mcp.call_tool("status", {}, ok_http())


def test_invalid_request_and_internal_errors_keep_bridge_alive():
    reply = mcp.handle([], ok_http())
    assert reply["error"]["code"] == -32600

    def broken_http(method, path, body=None):
        raise RuntimeError("boom")

    response = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                           "params": {"name": "hosts", "arguments": {}}},
                          broken_http)
    assert response["error"]["code"] == -32603
    init = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "initialize"}, ok_http())
    assert init["result"]["serverInfo"]["version"] == mcp.__version__
    called = mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                         "params": {"name": "hosts", "arguments": None}}, ok_http())
    assert "result" in called
    bad_params = mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                             "params": [1]}, ok_http())
    assert bad_params["error"]["code"] == -32602


def test_explain_returns_plan_without_submitting(monkeypatch):
    seen = {}
    plan = {"cmd": ["cargo", "test"], "image": "engine-ci:1.100.1", "adapter": "cargo",
            "source": "dispatch.toml", "schema": 1, "setup": [], "workdir": ".",
            "test_summary": None, "where": "remote", "host": None, "timeout": 1800,
            "caches": [], "artifacts": [], "needs": ["linux"], "cpus": None,
            "memory_mb": None}

    def resolve(repo, **kwargs):
        seen["repo"] = repo
        return plan

    def no_run(*args, **kwargs):
        raise AssertionError("explain must not submit")

    monkeypatch.setattr(mcp.profiles, "resolve", resolve)
    monkeypatch.setattr(mcp.job_runner, "run_job", no_run)
    out = mcp.call_tool("explain", {"repo_path": "/tmp/r"}, ok_http())
    assert json.loads(out["content"][0]["text"])["plan"] == plan
    assert seen["repo"] == "/tmp/r"
