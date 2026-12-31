import io
import json

import pytest

from dispatch import mcp


def ok_http(record=None):
    def call(method, path, body=None):
        if record is not None:
            record.append((method, path, body))
        if method == "POST" and path == "/v1/jobs":
            return 202, {"id": "bld-1", "state": "running"}
        if method == "GET" and path == "/v1/hosts":
            return 200, {"hosts": [{"name": "worker-c"}]}
        return 200, {"job": {"id": "bld-1", "state": "running"}}
    return call


def test_initialize_notification_ping_and_unknown():
    http = ok_http()
    init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, http)
    assert init["result"]["protocolVersion"] == mcp.LEGACY_PROTOCOL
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
    assert names == ["submit", "validate", "explain", "status", "jobs", "logs", "cancel",
                     "retry", "ack_cancel", "hosts", "images"]
    submit = next(t for t in listed["result"]["tools"] if t["name"] == "submit")
    assert submit["inputSchema"]["required"] == ["repo_path"]
    assert "wait" in submit["inputSchema"]["properties"]
    assert "env" in submit["inputSchema"]["properties"]
    assert "services" in submit["inputSchema"]["properties"]
    assert "install" in submit["inputSchema"]["properties"]
    assert "repo" not in submit["inputSchema"]["properties"]
    validate = next(t for t in listed["result"]["tools"] if t["name"] == "validate")
    assert "idempotency_key" in validate["inputSchema"]["properties"]


def test_tools_call_routes_to_api():
    record = []
    http = ok_http(record)
    assert "bld-1" in mcp.call_tool("submit",
                                    {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i"},
                                    http)["content"][0]["text"]
    assert record[-1][:2] == ("POST", "/v1/jobs")
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "artifacts": ["junit.xml"], "idempotency_key": "k",
                             "cpus": 1.5, "memory_mb": 256, "env": {"A": "one"},
                             "services": [{"name": "db", "image": "postgres:18",
                                           "ready": "pg_isready"}],
                             "install": ["apt-get update"]}, http)
    spec = record[-1][2]
    assert spec["artifacts"] == ["junit.xml"] and spec["idempotency_key"] == "k"
    assert spec["cpus"] == 1.5 and spec["memory_mb"] == 256
    assert spec["env"] == {"A": "one"} and spec["services"][0]["name"] == "db"
    assert spec["install"] == ["apt-get update"]
    mcp.call_tool("status", {"job_id": "bld-1"}, http)
    assert record[-1][:2] == ("GET", "/v1/jobs/bld-1")
    mcp.call_tool("cancel", {"job_id": "bld-1"}, http)
    assert record[-1][:2] == ("DELETE", "/v1/jobs/bld-1")
    mcp.call_tool("retry", {"job_id": "bld-1"}, http)
    assert record[-1][:2] == ("POST", "/v1/jobs/bld-1/retry")
    mcp.call_tool("ack_cancel", {"job_id": "bld-1"}, http)
    assert record[-1][:2] == ("POST", "/v1/jobs/bld-1/ack-cancel")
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
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i"},
                  ok_http())
    assert seen["run"][1]["blocking"] is False
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": False}, ok_http())
    assert seen["run"][1]["blocking"] is False
    mcp.call_tool("submit", {"repo_path": "/tmp/r", "cmd": ["x"], "image": "i",
                             "wait": True}, ok_http())
    assert seen["run"][1]["blocking"] is True
    mcp.call_tool("validate", {"repo_path": "/tmp/r", "wait": True,
                               "idempotency_key": "dedupe-me"}, ok_http())
    assert seen["run"][1]["blocking"] is True
    assert seen["run"][1]["idempotency_key"] == "dedupe-me"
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
    assert mcp._job_summary("raw") == "raw"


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
    assert lines[0]["result"]["protocolVersion"] == mcp.LEGACY_PROTOCOL


def test_resource_and_prompt_listing_is_empty_but_valid():
    for method, key in (("resources/list", "resources"),
                        ("resources/templates/list", "resourceTemplates"),
                        ("prompts/list", "prompts")):
        reply = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method}, ok_http())
        assert reply["result"][key] == []


def test_malformed_tool_arguments_are_invalid_params():
    for name, arguments in (("submit", {}), ("validate", {}), ("explain", {}), ("status", {}),
                            ("jobs", {"limit": 0}), ("logs", {}),
                            ("cancel", {}), ("retry", {}), ("ack_cancel", {}), ("hosts", []),
                            ("images", [])):
        response = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}},
                              ok_http())
        assert response["error"]["code"] == -32602, (name, arguments)
    with pytest.raises(ValueError):
        mcp.call_tool("status", {}, ok_http())


def test_jobs_lists_compact_summaries_with_filters():
    jobs = [
        {"id": "old", "repo": "my-app", "state": "done", "host": "worker-c", "created": 1,
         "logs": "old logs", "test_summary": {"passed": 1, "tests": 1},
         "artifacts": [], "timings": {"wait_seconds": 1, "run_seconds": 2}},
        {"id": "new", "repo": "my-app", "state": "running", "host": "worker-c", "created": 3,
         "logs": "new logs"},
        {"id": "other", "repo": "other", "state": "failed", "host": "worker-a", "created": 2,
         "logs": "other logs"},
        "ignore-me",
    ]
    requests = []

    def fake_http(method, path, body=None):
        requests.append((method, path))
        return 200, {"jobs": jobs}

    out = mcp.call_tool("jobs", {"limit": 2, "repo": "my-app", "state": "running",
                                 "host": "worker-c"}, fake_http)
    payload = json.loads(out["content"][0]["text"])
    assert requests == [("GET", "/v1/jobs?sort=created&order=desc&limit=2&repo=my-app&state=running&host=worker-c")]
    assert payload["count"] == 1 and payload["total_matching"] == 1
    assert payload["jobs"] == [{"id": "new", "repo": "my-app", "state": "running",
                                "host": "worker-c", "created": 3, "placement": "worker-c",
                                "terminal": False, "cancellable": True, "next": "poll"}]
    assert "logs" not in payload["jobs"][0]

    out = mcp.call_tool("jobs", {"limit": 2}, fake_http)
    payload = json.loads(out["content"][0]["text"])
    assert [job["id"] for job in payload["jobs"]] == ["new", "other"]
    assert payload["count"] == 2 and payload["total_matching"] == 3
    assert payload["jobs"][0]["next"] == "poll"
    assert payload["jobs"][1]["next"] == "logs"

    out = mcp.call_tool("jobs", {"repo": "", "state": "", "host": "", "limit": 100},
                        fake_http)
    assert json.loads(out["content"][0]["text"])["count"] == 3


@pytest.mark.parametrize("limit", [0, 101, -1, True, "10"])
def test_jobs_rejects_bad_limit(limit):
    with pytest.raises(ValueError, match="limit must be an integer between 1 and 100"):
        mcp.call_tool("jobs", {"limit": limit}, ok_http())


@pytest.mark.parametrize("field", ["repo", "state", "host"])
def test_jobs_rejects_non_string_filters(field):
    with pytest.raises(ValueError, match=field + " must be a string"):
        mcp.call_tool("jobs", {field: 7}, ok_http())


def test_jobs_reports_api_errors():
    out = mcp.call_tool("jobs", {}, lambda *a: (503, {"error": "down"}))
    payload = json.loads(out["content"][0]["text"])
    assert payload == {"status": 503, "jobs": [], "error": "down"}
    out = mcp.call_tool("jobs", {}, lambda *a: (200, "not-a-dict"))
    payload = json.loads(out["content"][0]["text"])
    assert payload == {"status": 200, "jobs": [], "error": "not-a-dict"}


def test_logs_full_tail_and_errors():
    job = {"id": "bld-1", "state": "done", "logs": "one\ntwo\nthree\n"}

    def fake_http(method, path, body=None):
        assert method == "GET" and path == "/v1/jobs/bld-1"
        return 200, job

    out = mcp.call_tool("logs", {"job_id": "bld-1"}, fake_http)
    payload = json.loads(out["content"][0]["text"])
    assert payload == {"status": 200, "job_id": "bld-1", "state": "done",
                       "logs": "one\ntwo\nthree\n", "truncated": False,
                       "failure": None}
    out = mcp.call_tool("logs", {"job_id": "bld-1", "tail": 2}, fake_http)
    payload = json.loads(out["content"][0]["text"])
    assert payload["logs"] == "two\nthree\n" and payload["truncated"] is True
    out = mcp.call_tool("logs", {"job_id": "bld-1", "tail": 3}, fake_http)
    payload = json.loads(out["content"][0]["text"])
    assert payload["logs"] == "one\ntwo\nthree\n" and payload["truncated"] is False

    out = mcp.call_tool("logs", {"job_id": "bld-1"},
                        lambda *a: (404, {"error": "unknown job"}))
    payload = json.loads(out["content"][0]["text"])
    assert payload == {"status": 404, "job_id": "bld-1", "error": "unknown job"}
    out = mcp.call_tool("logs", {"job_id": "bld-1"}, lambda *a: (200, "not-a-dict"))
    payload = json.loads(out["content"][0]["text"])
    assert payload == {"status": 200, "job_id": "bld-1", "error": "not-a-dict"}


@pytest.mark.parametrize("tail", [0, -1, True, "2"])
def test_logs_rejects_bad_tail(tail):
    with pytest.raises(ValueError, match="tail must be a positive integer"):
        mcp.call_tool("logs", {"job_id": "bld-1", "tail": tail}, ok_http())


def test_status_returns_compact_summary_and_error_passthrough():
    job = {"id": "bld-1", "repo": "my-app", "state": "running", "host": "worker-c",
           "logs": "big log", "created": 1, "updated": 2, "timings": {}}
    out = mcp.call_tool("status", {"job_id": "bld-1"}, lambda *a: (200, job))
    payload = json.loads(out["content"][0]["text"])
    assert payload["job"]["state"] == "running" and payload["job"]["next"] == "poll"
    assert "logs" not in payload["job"]
    done = dict(job, state="done")
    out = mcp.call_tool("status", {"job_id": "bld-1"}, lambda *a: (200, done))
    assert json.loads(out["content"][0]["text"])["job"]["next"] == "logs"
    out = mcp.call_tool("status", {"job_id": "bld-1"}, lambda *a: (404, {"error": "unknown job"}))
    assert json.loads(out["content"][0]["text"]) == {
        "status": 404, "job": {"error": "unknown job"}}


def test_ack_cancel_tool_success_error_and_validation():
    calls = []

    def http(method, path, body=None):
        calls.append((method, path, body))
        if "missing" in path:
            return 409, {"error": "job is not cancelled"}
        return 200, {"id": "bld-1", "state": "cancelled", "host": "worker-c",
                     "exit_code": None, "cache_hit": False}

    out = mcp.call_tool("ack_cancel", {"job_id": "bld-1"}, http)
    payload = json.loads(out["content"][0]["text"])
    assert payload["status"] == 200 and payload["job"]["id"] == "bld-1"
    assert payload["job"]["placement"] == "worker-c" and "isError" not in out
    assert calls[-1] == ("POST", "/v1/jobs/bld-1/ack-cancel", {})
    error = mcp.call_tool("ack_cancel", {"job_id": "missing"}, http)
    assert error.get("isError") is True
    assert json.loads(error["content"][0]["text"])["status"] == 409
    with pytest.raises(ValueError, match="job_id is required"):
        mcp.call_tool("ack_cancel", {}, http)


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


def test_protocol_payload_and_filter_edge_coverage():
    http = ok_http()
    assert mcp._job_payload({"id": "x", "_placement": "local"}) == {"id": "x"}
    with pytest.raises(ValueError, match="since must be a number"):
        mcp.call_tool("jobs", {"since": "bad"}, http)
    assert mcp._validate_modern({"params": []})["code"] == -32602
    assert mcp._validate_modern({"params": {}})["code"] == -32602
    assert mcp._tools_call_response(1, [], http)["error"]["code"] == -32602
    meta = {"_meta": {mcp.PROTOCOL_META: mcp.PROTOCOL, mcp.CAPS_META: {}}}
    assert mcp.handle({"jsonrpc": "2.0", "method": "unknown", "params": meta}, http) is None
    response = mcp.handle({"jsonrpc": "2.0", "id": 99, "method": "unknown",
                           "params": meta}, http)
    assert response["error"]["code"] == -32601
    assert mcp.handle({"jsonrpc": "2.0", "id": 100, "method": "ping",
                       "params": [1]}, http)["result"] == {}


def test_explain_returns_plan_without_submitting(monkeypatch):
    seen = {}
    plan = {"cmd": ["cargo", "test"], "image": "engine-ci:1.100.1", "adapter": "cargo",
            "source": "dispatch.toml", "schema": 1, "setup": [], "workdir": ".",
            "test_summary": None, "where": "remote", "host": None, "timeout": 1800,
            "caches": [], "artifacts": [], "needs": ["linux"], "cpus": None,
            "memory_mb": None, "env": {"A": "one"},
            "services": [{"name": "db", "image": "postgres:18",
                          "env": {"PASSWORD": "value"}, "ready": "pg_isready"}]}

    def resolve(repo, **kwargs):
        seen["repo"] = repo
        return plan

    def no_run(*args, **kwargs):
        raise AssertionError("explain must not submit")

    monkeypatch.setattr(mcp.profiles, "resolve", resolve)
    monkeypatch.setattr(mcp.job_runner, "run_job", no_run)
    out = mcp.call_tool("explain", {"repo_path": "/tmp/r"}, ok_http())
    explained = json.loads(out["content"][0]["text"])["plan"]
    assert explained["env"] == {"A": "<redacted>"}
    assert explained["services"][0]["env"] == {"PASSWORD": "<redacted>"}
    assert plan["env"] == {"A": "one"}
    assert seen["repo"] == "/tmp/r"
