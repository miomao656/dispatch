import hashlib
import json
import os
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from dispatch import agent as agent_mod
from dispatch import cli
from dispatch import mcp
from dispatch.server import Manager, make_server
from dispatch.store import Store

SPEC = {"repo": "my-app", "cmd": ["pytest", "-q"], "image": "python:3.14-slim",
        "needs": ["linux"], "tree_id": "abc123"}


def hdr(token):
    return {"X-Dispatch-Host-Token": token}


# -- server -----------------------------------------------------------

def test_job_listing_and_lookup(http_call, host, job):
    _, listing = http_call("GET", "/v1/jobs")
    assert listing["jobs"][0]["id"] == job["id"]
    _, single = http_call("GET", "/v1/jobs/" + job["id"])
    assert single["id"] == job["id"]
    assert http_call("GET", "/v1/jobs/nope")[0] == 404


def test_ready_with_workspace_and_unknown_job(http_call, host, job):
    assert http_call("POST", "/v1/jobs/nope/ready", {})[0] == 404
    code, body = http_call("POST", "/v1/jobs/%s/ready" % job["id"],
                           {"workspace": "/ws/custom"})
    assert code == 200 and body["workspace"] == "/ws/custom"
    _, second = http_call("POST", "/v1/jobs", SPEC)
    outside = http_call("POST", "/v1/jobs/%s/ready" % second["id"],
                        {"workspace": "/etc/passwd"})
    assert outside[0] == 400


def test_unknown_routes_and_bad_json(http_call):
    assert http_call("POST", "/v1/nope", {})[0] == 404
    assert http_call("DELETE", "/v1/nope")[0] == 404
    assert http_call("PATCH", "/v1/nope", {})[0] == 404
    request = urllib.request.Request(http_call.base + "/v1/jobs", data=b"{bad", method="POST")
    request.add_header("Content-Type", "application/json")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=5)
    assert excinfo.value.code == 400
    request = urllib.request.Request(http_call.base + "/v1/hosts/worker-c", data=b"{bad",
                                     method="PATCH")
    request.add_header("Content-Type", "application/json")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=5)
    assert excinfo.value.code == 400


def test_drained_host_takes_no_work(http_call, host, manager):
    http_call("POST", "/v1/hosts/worker-c/drain")
    _, job = http_call("POST", "/v1/jobs", SPEC)
    assert job["state"] == "local"
    _, queued = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="remote-drain",
                                                   where="remote"))
    assert queued["state"] == "queued"
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []}, hdr(host["token"]))
    assert beat["lease"] is None
    assert manager.store.get_job(queued["id"])["state"] == "queued"


def test_requested_host_places_on_that_worker_and_queues_otherwise(http_call, host):
    _, worker_a = http_call("POST", "/v1/hosts",
                        {"name": "worker-a", "slots": 1, "labels": ["linux"], "uid": 0})
    # worker-c wins despite worker-a sorting first / being idle: host is a placement constraint.
    code, pinned = http_call("POST", "/v1/jobs", dict(SPEC, host="worker-c"))
    assert code == 202 and pinned["host"] == "worker-c"
    http_call("POST", "/v1/jobs/%s/ready" % pinned["id"], {})
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host["token"]))
    assert beat["lease"]["job"] == pinned["id"]
    http_call("POST", "/v1/attempts/%s/finish" % pinned["id"], {"exit": 0},
              hdr(host["token"]))
    # A busy/draining requested host queues the job; another idle worker must not take it.
    http_call("POST", "/v1/hosts/worker-c/drain")
    _, queued = http_call("POST", "/v1/jobs", dict(SPEC, tree_id="t2", host="worker-c"))
    assert queued["state"] == "queued" and queued["host"] is None
    _, beat = http_call("POST", "/v1/hosts/worker-a/heartbeat", {"running": []},
                        hdr(worker_a["token"]))
    assert beat["lease"] is None
    http_call("POST", "/v1/hosts/worker-c/undrain")
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host["token"]))
    assert beat["lease"] is None
    assert http_call("GET", "/v1/jobs/" + queued["id"])[1]["state"] == "pending_sync"
    http_call("POST", "/v1/jobs/%s/ready" % queued["id"], {})
    _, beat = http_call("POST", "/v1/hosts/worker-c/heartbeat", {"running": []},
                        hdr(host["token"]))
    assert beat["lease"]["job"] == queued["id"]


def test_queued_job_skipped_for_incompatible_host(http_call):
    _, mac = http_call("POST", "/v1/hosts", {"name": "mac", "labels": ["darwin"], "slots": 1})
    _, job = http_call("POST", "/v1/jobs", SPEC)
    assert job["state"] == "local"
    _, queued = http_call("POST", "/v1/jobs", dict(SPEC, where="remote", tree_id="remote-darwin"))
    assert queued["state"] == "queued"
    _, beat = http_call("POST", "/v1/hosts/mac/heartbeat", {"running": []}, hdr(mac["token"]))
    assert beat["lease"] is None


def test_manager_unknown_entities(manager):
    assert manager.get_job("nope")[1] == 404
    assert manager.ready("nope", {})[1] == 404
    assert manager.append_log("nope", "x", "worker-c")[1] == 404
    assert manager.finish("nope", {}, "worker-c")[1] == 404
    assert manager.local_result("nope", {})[1] == 404
    assert manager.cancel("nope")[1] == 404
    assert manager.retry("nope")[1] == 404
    assert manager.heartbeat({}, "ghost")[1] == 404


def test_auth_branches(tmp_path):
    manager = Manager(Store(str(tmp_path / "a.db")), token="s3")
    srv, _ = make_server(port=0, manager=manager)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]

    def call(method, path, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    try:
        _, created = call("POST", "/v1/hosts", {"name": "worker-c"}, token="s3")
        for method, path, payload in [
            ("POST", "/v1/jobs/x/ready", {}),
            ("POST", "/v1/jobs/x/local-result", {}),
            ("POST", "/v1/jobs/x/local-artifact", {"data": ""}),
            ("POST", "/v1/jobs/x/retry", {}),
            ("POST", "/v1/jobs/x/ack-cancel", {}),
            ("POST", "/v1/hosts/worker-c/drain", {}),
            ("POST", "/v1/hosts/worker-c/rotate", {}),
            ("PATCH", "/v1/hosts/worker-c", {"ssh_host": "x"}),
            ("DELETE", "/v1/hosts/worker-c", None),
            ("DELETE", "/v1/jobs/x", None),
        ]:
            assert call(method, path, payload)[0] == 401
        assert call("PATCH", "/v1/hosts/worker-c", {"ssh_host": "x"}, token="s3")[0] == 200
        assert call("POST", "/v1/hosts/worker-c/drain", {}, token="s3")[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()


# -- agent ------------------------------------------------------------

def test_sweep_survives_unreadable_entry(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "bad").mkdir()

    def boom(path):
        raise OSError("denied")

    monkeypatch.setattr(agent_mod.os.path, "getmtime", boom)
    assert agent_mod.sweep_workspaces(str(root), 60, now=1000) == []


def test_prune_survives_size_errors(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    directory = root / "d"
    directory.mkdir(parents=True)
    (directory / "f").write_text("x")

    def boom(path):
        raise OSError("no size")

    monkeypatch.setattr(agent_mod.os.path, "getsize", boom)
    assert agent_mod.prune_caches(str(root), 1) == []


def test_docker_runner_pipes_lines(monkeypatch):
    class FakeProc:
        stdout = iter(["a\n", "b\n"])

        def wait(self):
            return 7

    monkeypatch.setattr(agent_mod.subprocess, "Popen", lambda *a, **k: FakeProc())
    lines = []
    assert agent_mod._docker_runner(["docker"], lines.append) == 7
    assert lines == ["a\n", "b\n"]


def test_agent_post_sends_host_token(monkeypatch):
    captured = {}

    class Response:
        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = {k.lower(): v for k, v in request.headers.items()}
        return Response()

    monkeypatch.setattr(agent_mod.urllib.request, "urlopen", fake_urlopen)
    agent = agent_mod.Agent("worker-c", "http://srv", "tok")
    assert agent.post("/v1/x", {"a": 1}) == {"ok": True}
    assert captured["url"] == "http://srv/v1/x"
    assert captured["headers"].get("x-dispatch-host-token") == "tok"


# -- cli --------------------------------------------------------------

def test_http_json_sends_token_and_extra_headers(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        seen["headers"] = {k.lower(): v for k, v in request.headers.items()}
        return Response()

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)
    assert cli.http_json("GET", "http://x", token="t", headers={"X-Extra": "1"}) == (200, {})
    assert seen["headers"]["authorization"] == "Bearer t"
    assert seen["headers"]["x-extra"] == "1"


def test_tree_id_survives_missing_git(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no git")

    monkeypatch.setattr(__import__("dispatch.runner", fromlist=["subprocess"]).subprocess, "run", boom)
    assert cli.tree_id("/tmp") == hashlib.sha256(b"").hexdigest()[:16]


def test_sync_tree_rsync_without_stats_line(monkeypatch):
    def fake(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "ssh":
            return SimpleNamespace(returncode=0 if "command -v rsync" not in str(cmd) else 0)
        return SimpleNamespace(returncode=0, stdout="no stats here\n", stderr="")

    monkeypatch.setattr(__import__("dispatch.runner", fromlist=["subprocess"]).subprocess, "run", fake)
    assert cli.sync_tree("/src", "worker-c", "/ws") == "rsync"


def test_wait_polls_until_terminal_and_times_out():
    replies = [(200, {"state": "running"}), (200, {"state": "done", "exit_code": 0})]

    def client(method, path):
        return replies.pop(0)

    assert cli._wait(client, "bld-1", timeout=5, interval=0)[ "state"] == "done"

    def stuck(method, path):
        return 200, {"state": "running"}

    assert cli._wait(stuck, "bld-1", timeout=0) == {}


# -- mcp --------------------------------------------------------------

def test_tools_call_success_response():
    response = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "status",
                                      "arguments": {"job_id": "bld-1"}}},
                          http=lambda method, path, body=None: (200, {"job": {"id": "bld-1"}}))
    assert response["result"]["content"][0]["type"] == "text"
