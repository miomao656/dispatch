import json
import sqlite3

import pytest

from dispatch.store import Store


def make_job(job_id="bld-1", **over):
    base = {"id": job_id, "repo": "r", "cmd": '["pytest"]', "image": "img",
            "needs": '["linux"]', "requested": "auto", "tree_id": "t1",
            "caches": "[]", "state": "queued", "host": None, "workspace": None,
            "timeout_s": 60, "created": 10.0, "updated": 10.0, "lease_until": 0,
            "attempts": 0, "cache_hit": 0, "exit_code": None, "duration": None,
            "logs": "", "error": None}
    base.update(over)
    return base


def test_add_and_get_host(store):
    host = store.add_host("worker-c", ["linux", "linux"], 2, "tok", 1000,
                          ssh_host="user@worker-c.tail.example")
    assert host["name"] == "worker-c"
    assert host["ssh_host"] == "user@worker-c.tail.example"
    assert host["slots"] == 2
    assert host["protocol"] == 1 and json.loads(host["running"]) == []
    assert store.get_host("worker-c")["token"] == "tok"
    assert store.get_host("nope") is None
    assert [h["name"] for h in store.list_hosts()] == ["worker-c"]


def test_host_settings_update(store):
    store.add_host("worker-c", ["linux"], 1, "tok")
    updated = store.update_host("worker-c", ssh_host="100.64.0.5", labels=["gpu", "linux"],
                                slots=3, uid=1001, workspace_root="/srv/ws")
    assert updated["ssh_host"] == "100.64.0.5"
    assert updated["labels"] == '["gpu", "linux"]'
    assert updated["slots"] == 3 and updated["uid"] == 1001
    assert updated["workspace_root"] == "/srv/ws"
    assert store.update_host("worker-c")["name"] == "worker-c"
    with pytest.raises(ValueError):
        store.update_host("worker-c", bogus=1)


def test_duplicate_host_raises(store):
    store.add_host("worker-c", ["linux"], 1, "tok")
    with pytest.raises(ValueError):
        store.add_host("worker-c", ["linux"], 1, "tok2")


def test_host_status_validation(store):
    store.add_host("worker-c", ["linux"], 1, "tok")
    assert store.set_host_status("worker-c", "draining")["status"] == "draining"
    with pytest.raises(ValueError):
        store.set_host_status("worker-c", "sleeping")


def test_touch_host_updates_last_seen(store):
    store.add_host("worker-c", ["linux"], 1, "tok")
    store.touch_host("worker-c", 123.0)
    assert store.get_host("worker-c")["last_seen"] == 123.0
    store.touch_host("worker-c", 124.0, backend="native", protocol=2,
                     running=["bld-2", "bld-1", "bld-2"])
    host = store.get_host("worker-c")
    assert host["backend"] == "native" and host["protocol"] == 2
    assert json.loads(host["running"]) == ["bld-1", "bld-2"]
    with pytest.raises(ValueError):
        store.touch_host("worker-c", 125.0, backend="invalid")
    with pytest.raises(ValueError):
        store.touch_host("worker-c", 125.0, protocol=True)
    with pytest.raises(ValueError):
        store.touch_host("worker-c", 125.0, protocol="2")
    with pytest.raises(ValueError):
        store.add_host("bad-backend", ["linux"], 1, "tok", backend="invalid")


def test_job_crud_and_running_count(store):
    store.create_job(make_job())
    assert store.get_job("bld-1")["state"] == "queued"
    assert store.get_job("bld-1")["cancel_ack"] == 1
    store.update_job("bld-1", state="running", host="worker-c")
    assert store.running_count("worker-c") == 1
    assert store.running_count("worker-a") == 0
    assert [j["id"] for j in store.list_jobs()] == ["bld-1"]


def test_update_job_guards_fields(store):
    store.create_job(make_job())
    assert store.update_job("bld-1")["state"] == "queued"
    assert store.update_job("bld-1", cancel_ack=0)["cancel_ack"] == 0
    with pytest.raises(ValueError):
        store.update_job("bld-1", repo="nope")
    with pytest.raises(ValueError):
        store.update_job("bld-1", token="nope")


def test_query_and_count_jobs_filter_and_skip_non_failed_logs(store):
    store.create_job(make_job("a", repo="r", repo_path="/a", state="done",
                              created=10.0, updated=10.0, logs="done " * 100))
    store.create_job(make_job("b", repo="r", repo_path="/b", state="failed",
                              host="worker-c", created=20.0, updated=20.0,
                              logs="SDK directory is not writable"))
    store.create_job(make_job("c", repo="other", repo_path="/a", state="cancelled",
                              host="worker-c", created=30.0, updated=30.0,
                              logs="cancelled log"))
    store.create_job(make_job("d", repo="r", repo_path="/b", state="done",
                              created=40.0, updated=40.0, logs="done log"))

    rows = store.query_jobs(order="desc", limit=2)
    assert [row["id"] for row in rows] == ["d", "c"]
    assert rows[0]["logs"] == "" and rows[1]["logs"] == ""
    failed = store.query_jobs(state="failed")
    assert [row["id"] for row in failed] == ["b"]
    assert failed[0]["logs"] == "SDK directory is not writable"
    assert [row["id"] for row in store.query_jobs(repo="r", repo_path="/b")] == ["b", "d"]
    assert [row["id"] for row in store.query_jobs(host="worker-c")] == ["b", "c"]
    assert [row["id"] for row in store.query_jobs(since=20)] == ["b", "c", "d"]
    assert store.count_jobs() == 4
    assert store.count_jobs(repo="r", state="done", since=15) == 1
    assert store.job_state_counts() == {"done": 2, "failed": 1, "cancelled": 1}
    meta = store.query_jobs_meta()
    assert [row["id"] for row in meta] == ["a", "b", "c", "d"]
    assert all("logs" not in row for row in meta)
    assert store.jobs_with_logs([]) == []
    selected = store.jobs_with_logs(["b", "d", "missing"])
    assert [row["id"] for row in selected] == ["b", "d"]
    assert selected[0]["logs"] == "SDK directory is not writable"
    assert selected[1]["logs"] == ""


def test_find_cache_respects_ttl_and_exit(store):
    store.create_job(make_job(exit_code=0, state="done", updated=100.0))
    hit = store.find_cache("t1", '["pytest"]', "img", '["linux"]', now=150, ttl=100, repo="r")
    assert hit and hit["id"] == "bld-1"
    assert store.find_cache("t1", '["pytest"]', "img", '["linux"]', now=300, ttl=100,
                            repo="r") is None
    assert store.find_cache("t2", '["pytest"]', "img", '["linux"]', now=150, ttl=100,
                            repo="r") is None
    assert store.find_cache("t1", '["pytest"]', "img", '["linux"]', now=150, ttl=100,
                            repo="other") is None


def test_find_cache_ignores_failed_jobs(store):
    store.create_job(make_job(exit_code=1, state="failed", updated=100.0))
    assert store.find_cache("t1", '["pytest"]', "img", '["linux"]', now=150, ttl=100,
                            repo="r") is None


def test_find_cache_isolates_env_and_services(store):
    common = {"tree_id": "t1", "cmd": '["pytest"]', "image": "img",
              "needs": '["linux"]', "state": "done", "exit_code": 0, "updated": 100.0}
    store.create_job(make_job(job_id="default", **common))
    store.create_job(make_job(job_id="env", env='{"A": "1"}', **common))
    store.create_job(make_job(job_id="service", services='[{"name": "db"}]', **common))
    args = ("t1", '["pytest"]', "img", '["linux"]')
    assert store.find_cache(*args, now=150, ttl=100, repo="r")["id"] == "default"
    assert store.find_cache(*args, now=150, ttl=100, repo="r",
                            env_json='{"A": "1"}')["id"] == "env"
    assert store.find_cache(*args, now=150, ttl=100, repo="r",
                            services_json='[{"name": "db"}]')["id"] == "service"
    assert store.find_cache(*args, now=150, ttl=100, repo="r",
                            env_json='{"A": "2"}') is None


def test_find_cache_isolates_caches_cpus_and_memory(store):
    common = {"tree_id": "t1", "cmd": '["pytest"]', "image": "img",
              "needs": '["linux"]', "state": "done", "exit_code": 0, "updated": 100.0}
    store.create_job(make_job(job_id="default", **common))
    store.create_job(make_job(
        job_id="resources", caches='[{"key": "k", "path": "p"}]',
        cpus=2.0, memory_mb=256, **common))
    store.create_job(make_job(
        job_id="other-cache", caches='[{"key": "other", "path": "p"}]',
        cpus=2.0, memory_mb=256, **common))
    args = ("t1", '["pytest"]', "img", '["linux"]')
    assert store.find_cache(*args, now=150, ttl=100, repo="r")["id"] == "default"
    caches = '[{"key": "k", "path": "p"}]'
    assert store.find_cache(*args, now=150, ttl=100, repo="r", caches_json=caches,
                            cpus=2.0, memory_mb=256)["id"] == "resources"
    assert store.find_cache(*args, now=150, ttl=100, repo="r", caches_json=caches,
                            cpus=1.0, memory_mb=256) is None
    assert store.find_cache(*args, now=150, ttl=100, repo="r", caches_json=caches,
                            cpus=2.0, memory_mb=128) is None
    assert store.find_cache(*args, now=150, ttl=100, repo="r", caches_json="[]",
                            cpus=2.0, memory_mb=256) is None


def test_requeue_increments_generation_and_resets_service_state(store):
    store.create_job(make_job(state="done", generation=1,
                              services_state='[{"name": "db", "state": "ready"}]',
                              artifacts='[{"size": 3}]', test_summary='{"tests": 1}'))
    updated = store.requeue_job("bld-1", "done", 20.0)
    assert updated["generation"] == 2
    assert updated["services_state"] == "[]"
    assert updated["artifacts"] == "[]" and updated["test_summary"] is None
    assert updated["attempts"] == 0


def test_memory_store_works():
    mem = Store(":memory:")
    mem.create_job(make_job())
    assert mem.get_job("bld-1")["repo"] == "r"


def test_claim_assign_and_purge(store):
    store.create_job(make_job(state="ready"))
    assert store.claim_ready("bld-1", "worker-c", now=50, ttl=60) is True
    assert store.get_job("bld-1")["started_at"] == 50
    assert store.claim_ready("bld-1", "worker-c", now=60, ttl=60) is False
    store.create_job(make_job(job_id="bld-2", state="queued"))
    assert store.assign_queued("bld-2", "worker-a", "/ws/bld-2", now=10,
                               ssh_host="user@worker-a.tail.example") is True
    assert store.get_job("bld-2")["ssh_host"] == "user@worker-a.tail.example"
    assert store.get_job("bld-2")["state"] == "pending_sync"
    assert store.assign_queued("bld-2", "worker-a", "/ws/bld-2", now=11) is False
    store.create_job(make_job(job_id="bld-3", state="done", updated=1.0))
    store.create_job(make_job(job_id="bld-4", state="running", updated=1.0))
    assert store.purge_terminal(before=100) == 1
    assert store.get_job("bld-3") is None and store.get_job("bld-4") is not None
    store.close()


def test_idempotency_key_lookup_and_uniqueness(store):
    assert store.find_idempotent("") is None
    store.create_job(make_job(job_id="a", idempotency_key="key-1"))
    assert store.find_idempotent("key-1")["id"] == "a"
    with pytest.raises(sqlite3.IntegrityError):
        store.create_job(make_job(job_id="b", idempotency_key="key-1"))


def test_host_workspace_root_and_migration(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    raw = sqlite3.connect(path)
    raw.execute("""CREATE TABLE hosts (
        name TEXT PRIMARY KEY, labels TEXT NOT NULL, slots INTEGER NOT NULL,
        token TEXT NOT NULL, uid INTEGER NOT NULL DEFAULT 1000,
        status TEXT NOT NULL DEFAULT 'ready', last_seen REAL NOT NULL DEFAULT 0)""")
    raw.commit()
    raw.close()
    migrated = Store(path)
    host = migrated.add_host("worker-c", ["linux"], 1, "tok", 1000, "/home/worker/dispatch/ws")
    assert host["workspace_root"] == "/home/worker/dispatch/ws"
    assert host["ssh_host"] == "worker-c"
    assert host["backend"] == "docker"
    migrated.close()


def test_legacy_hosts_require_explicit_docker_advertisement(tmp_path):
    import time
    from dispatch import scheduler

    path = str(tmp_path / "legacy-backend.db")
    raw = sqlite3.connect(path)
    raw.execute("""CREATE TABLE hosts (
        name TEXT PRIMARY KEY, labels TEXT NOT NULL, slots INTEGER NOT NULL,
        token TEXT NOT NULL, uid INTEGER NOT NULL DEFAULT 1000,
        status TEXT NOT NULL DEFAULT 'ready', last_seen REAL NOT NULL DEFAULT 0)""")
    raw.execute("INSERT INTO hosts(name, labels, slots, token, last_seen) VALUES(?,?,?,?,?)",
                ("legacy", '["linux"]', 1, "token", time.time()))
    raw.commit()
    raw.close()
    migrated = Store(path)
    host = migrated.get_host("legacy")
    assert host["backend"] == "native"
    assert host["protocol"] == 1 and json.loads(host["running"]) == []
    columns = {row[1]: row for row in migrated._db.execute("PRAGMA table_info(hosts)")}
    assert columns["backend"][4] == "'native'"
    assert columns["protocol"][4] == "1"
    assert columns["running"][4] == "'[]'"
    assert not scheduler.host_eligible(host, {"services": True}, 0, time.time(), 30)
    migrated.touch_host("legacy", time.time(), backend="docker")
    assert scheduler.host_eligible(migrated.get_host("legacy"),
                                   {"services": True}, 0, time.time(), 30)
    migrated.close()


def test_old_jobs_table_gets_requested_host_migration(tmp_path):
    import sqlite3
    path = str(tmp_path / "old-jobs.db")
    raw = sqlite3.connect(path)
    raw.execute("""CREATE TABLE jobs (
        id TEXT PRIMARY KEY, repo TEXT NOT NULL, cmd TEXT NOT NULL, image TEXT NOT NULL,
        needs TEXT NOT NULL, requested TEXT NOT NULL, tree_id TEXT NOT NULL,
        caches TEXT NOT NULL, state TEXT NOT NULL, host TEXT, workspace TEXT,
        exit_code INTEGER, duration REAL, attempts INTEGER NOT NULL DEFAULT 0,
        cache_hit INTEGER NOT NULL DEFAULT 0, timeout_s INTEGER NOT NULL DEFAULT 600,
        created REAL NOT NULL, updated REAL NOT NULL,
        lease_until REAL NOT NULL DEFAULT 0, logs TEXT NOT NULL DEFAULT '', error TEXT)""")
    raw.commit()
    raw.close()
    migrated = Store(path)
    job = migrated.create_job({"id": "bld-1", "repo": "r", "cmd": "[]", "image": "i",
                               "created": 1, "updated": 1})
    assert job["requested_host"] == ""
    assert job["env"] == "{}" and job["services"] == "[]"
    assert job["generation"] == 1 and job["services_state"] == "[]"
    assert job["cancel_ack"] == 1
    migrated.close()


def test_cancel_ack_migration_marks_hosted_cancelled_unacked(tmp_path):
    import time
    from dispatch.server import Manager

    path = str(tmp_path / "legacy-cancelled.db")
    raw = sqlite3.connect(path)
    raw.execute("""CREATE TABLE jobs (
        id TEXT PRIMARY KEY, repo TEXT NOT NULL, cmd TEXT NOT NULL, image TEXT NOT NULL,
        needs TEXT NOT NULL, requested TEXT NOT NULL, tree_id TEXT NOT NULL,
        caches TEXT NOT NULL, state TEXT NOT NULL, host TEXT, workspace TEXT,
        exit_code INTEGER, duration REAL, attempts INTEGER NOT NULL DEFAULT 0,
        cache_hit INTEGER NOT NULL DEFAULT 0, timeout_s INTEGER NOT NULL DEFAULT 600,
        created REAL NOT NULL, updated REAL NOT NULL,
        lease_until REAL NOT NULL DEFAULT 0, logs TEXT NOT NULL DEFAULT '', error TEXT)""")
    raw.execute("""INSERT INTO jobs(
        id, repo, cmd, image, needs, requested, tree_id, caches, state, host, workspace,
        exit_code, duration, attempts, cache_hit, timeout_s, created, updated, lease_until,
        logs, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("old-cancelled", "r", "[]", "i", "[]", "auto", "t", "[]", "cancelled",
         "worker-c", None, 0, 1, 0, 0, 60, 1, 1, 0, "", None))
    raw.commit()
    raw.close()
    migrated = Store(path)
    assert migrated.get_job("old-cancelled")["cancel_ack"] == 0
    manager = Manager(migrated)
    assert manager.retry("old-cancelled")[1] == 409
    migrated.update_job("old-cancelled", cancel_ack=2)
    assert manager.retry("old-cancelled")[1] == 409
    migrated.add_host("worker-c", ["linux"], 1, "token")
    migrated.touch_host("worker-c", time.time())
    manager.heartbeat({"running": []}, "worker-c")
    assert migrated.get_job("old-cancelled")["cancel_ack"] == 1
    assert manager.retry("old-cancelled")[1] == 200
    migrated.close()


def test_host_token_rotation_and_deletion(store):
    store.add_host("worker-c", ["linux"], 1, "old")
    assert store.set_host_token("worker-c", "new")["token"] == "new"
    assert store.delete_host("worker-c") is True
    assert store.get_host("worker-c") is None


def test_update_job_cas_checks_expected_state_and_fields(store):
    store.create_job(make_job(state="queued"))
    assert store.update_job_cas("bld-1", {"state": "ready"}, {"state": "running"},
                                10.0) is None
    assert store.get_job("bld-1")["state"] == "queued"
    updated = store.update_job_cas("bld-1", {"state": "queued"}, {"state": "running"},
                                   10.0)
    assert updated["state"] == "running" and updated["updated"] == 10.0
    with pytest.raises(ValueError):
        store.update_job_cas("bld-1", {"state": "running"}, {"repo": "x"}, 11.0)
    updated = store.update_job_cas("bld-1", {"state": "running"}, {"cancel_ack": 0}, 12.0)
    assert updated["cancel_ack"] == 0
