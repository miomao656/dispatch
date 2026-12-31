import json
import threading
import urllib.error
import urllib.request

import pytest

from dispatch.server import Manager, make_server
from dispatch.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "dispatch.db"))


@pytest.fixture
def manager(store):
    return Manager(store, lease_ttl=60, staleness=30, workspace_root="/ws")


@pytest.fixture
def server(manager):
    srv, mgr = make_server(port=0, manager=manager)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv, mgr
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def http_call(server):
    srv, _ = server
    base = "http://127.0.0.1:%d" % srv.server_address[1]

    def call(method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read().decode()
                content_type = response.headers.get("Content-Type", "")
                if "json" in content_type:
                    return response.status, json.loads(raw)
                return response.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw

    call.base = base
    return call


@pytest.fixture
def host(http_call):
    status, body = http_call("POST", "/v1/hosts",
                             {"name": "worker-c", "slots": 1, "labels": ["linux"], "uid": 1000})
    assert status == 201
    code, _ = http_call("POST", "/v1/hosts/worker-c/heartbeat", {
        "running": [], "inventory": {
            "agent_version": "2.5.0", "features": ["docker", "install", "services"]}},
                        {"X-Dispatch-Host-Token": body["token"]})
    assert code == 200
    return {"name": "worker-c", "token": body["token"]}


@pytest.fixture
def job(http_call, host):
    status, body = http_call("POST", "/v1/jobs",
                             {"repo": "my-app", "cmd": ["pytest", "-q"],
                              "image": "python:3.14-slim", "needs": ["linux"],
                              "tree_id": "abc123"})
    assert status == 202
    return body
