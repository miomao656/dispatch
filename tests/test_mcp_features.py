import json
import time

import pytest

from dispatch import mcp


def parse(result):
    return json.loads(result["content"][0]["text"])


def test_retry_tool_install_and_fix_cases():
    calls = []

    def http(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET" and path == "/v1/jobs/bld-1":
            return 200, {"id": "bld-1", "state": "failed",
                         "failure": {"summary": "Missing SDK", "hint": "fix",
                                     "install": ["echo fix"]}}
        if method == "GET" and path == "/v1/jobs/bld-no-fix":
            return 200, {"id": "bld-no-fix", "state": "failed", "failure": {}}
        if method == "GET" and path == "/v1/jobs/bld-missing":
            return 404, {"error": "unknown job"}
        if method == "POST" and path == "/v1/jobs/bld-1/retry":
            return 200, {"id": "bld-1", "state": "queued"}
        raise AssertionError((method, path, body))

    payload = parse(mcp.call_tool("retry", {"job_id": "bld-1", "install": ["echo x"]}, http))
    assert payload["status"] == 200 and payload["job"]["state"] == "queued"
    assert calls[-1] == ("POST", "/v1/jobs/bld-1/retry", {"install": ["echo x"]})

    calls.clear()
    payload = parse(mcp.call_tool("retry", {"job_id": "bld-1", "fix": True,
                                           "install": ["echo x"]}, http))
    assert calls[0] == ("GET", "/v1/jobs/bld-1", None)
    assert calls[1] == ("POST", "/v1/jobs/bld-1/retry",
                        {"install": ["echo x", "echo fix"]})
    assert payload["status"] == 200

    no_fix = mcp.call_tool("retry", {"job_id": "bld-no-fix", "fix": True}, http)
    assert no_fix["isError"] is True
    assert "no automatic fix" in parse(no_fix)["error"]
    missing = mcp.call_tool("retry", {"job_id": "bld-missing", "fix": True}, http)
    assert missing["isError"] is True and parse(missing)["error"] == "unknown job"
    for args, match in (
            ({"job_id": "bld-1", "install": "x"}, "install"),
            ({"job_id": "bld-1", "install": [1]}, "install"),
            ({"job_id": "bld-1", "fix": "yes"}, "fix must be a boolean"),
            ({}, "job_id is required")):
        with pytest.raises(ValueError, match=match):
            mcp.call_tool("retry", args, http)


def test_job_summary_failure_queue_reason_and_logs():
    summary = mcp._job_summary({
        "id": "bld-1", "state": "failed", "exit_code": 1,
        "failure": {"kind": "build", "summary": "Build failed", "hint": "check"},
    })
    assert summary["failure"]["kind"] == "build"
    queued = mcp._job_summary({"id": "bld-2", "state": "queued",
                               "queue_reason": "waiting for a Docker worker"})
    assert queued["queued_reason"] == "waiting for a Docker worker"
    generic = mcp._job_summary({"id": "bld-3", "state": "queued"})
    assert "no eligible worker" in generic["queued_reason"]

    def http(method, path, body=None):
        if path == "/v1/jobs/bld-1":
            return 200, {"id": "bld-1", "state": "failed", "logs": "boom",
                         "failure": {"kind": "build", "summary": "Build failed"}}
        raise AssertionError((method, path))

    out = parse(mcp.call_tool("logs", {"job_id": "bld-1", "tail": 5}, http))
    assert out["failure"]["kind"] == "build" and out["logs"] == "boom"


def test_explain_advice_preflight_and_images(tmp_path):
    repo = tmp_path / "repo"
    app = repo / "androidApp" / "app"
    app.mkdir(parents=True)
    (repo / "androidApp" / "gradlew").write_text("")
    (app / "build.gradle.kts").write_text("compileSdk = 37\ncompileSdkMinor = 1\n")
    (repo / ".dispatch").mkdir()
    (repo / ".dispatch" / "build.json").write_text(json.dumps({
        "schema": 2, "adapter": "gradle", "image": "dispatch-android-sdk:37",
        "workdir": "androidApp", "cmd": ["./gradlew", "test"], "needs": ["linux"],
    }))
    hosts = [{
        "name": "thor", "status": "ready", "backend": "docker", "labels": ["linux"],
        "agent_version": "2.5.0", "features": ["docker", "install"],
        "disk_free_mb": 2048, "cache_used_mb": 512,
        "images": [{"name": "dispatch-android-sdk:37", "id": "sha256:base",
                    "size_mb": 10, "created": 1, "derived": False}],
    }]

    def http(method, path, body=None):
        if method == "GET" and path == "/v1/hosts":
            return 200, {"hosts": hosts}
        raise AssertionError((method, path))

    payload = parse(mcp.call_tool("explain", {"repo_path": str(repo)}, http))
    assert payload["plan"]["image"] == "dispatch-android-sdk:37"
    assert payload["advice"][0]["kind"] == "android_sdk"
    assert payload["preflight"]["eligible_hosts"] == ["thor"]
    assert payload["preflight"]["hosts"][0]["base_image_id"] == "sha256:base"

    images = parse(mcp.call_tool("images", {}, http))
    assert images["images"]["cargo"] == "engine-ci:1.100.1"
    assert images["hosts"]["thor"]["agent_version"] == "2.5.0"
    assert images["hosts"]["thor"]["features"] == ["docker", "install"]
    assert images["hosts"]["thor"]["images"][0]["name"] == "dispatch-android-sdk:37"

    def broken_hosts(method, path, body=None):
        if method == "GET" and path == "/v1/hosts":
            return 500, {"error": "down"}
        raise AssertionError((method, path))

    payload = parse(mcp.call_tool("explain", {"repo_path": str(repo)}, broken_hosts))
    assert "preflight" not in payload and "advice" in payload
    images = parse(mcp.call_tool("images", {}, broken_hosts))
    assert images["hosts"] == {}
    mixed_hosts = [{"name": "thor", "agent_version": "2.5.0"},
                   {"name": 5}, "bad", {"agent_version": "no-name"}]
    images = parse(mcp.call_tool(
        "images", {}, lambda method, path, body=None: (200, {"hosts": mixed_hosts})))
    assert list(images["hosts"]) == ["thor"]


def test_tools_list_retry_schema():
    listed = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        lambda *a: (200, {"tools": []}))
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
    assert "install" in tools["retry"]["inputSchema"]["properties"]
    assert "fix" in tools["retry"]["inputSchema"]["properties"]
    assert "preflight" in tools["explain"]["description"]
