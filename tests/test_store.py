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


def test_job_crud_and_running_count(store):
    store.create_job(make_job())
    assert store.get_job("bld-1")["state"] == "queued"
    store.update_job("bld-1", state="running", host="worker-c")
    assert store.running_count("worker-c") == 1
    assert store.running_count("worker-a") == 0
    assert [j["id"] for j in store.list_jobs()] == ["bld-1"]


def test_update_job_guards_fields(store):
    store.create_job(make_job())
    assert store.update_job("bld-1")["state"] == "queued"
    with pytest.raises(ValueError):
        store.update_job("bld-1", repo="nope")
    with pytest.raises(ValueError):
        store.update_job("bld-1", token="nope")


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
