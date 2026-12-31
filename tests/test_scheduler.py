import json

from dispatch import scheduler


def host(name="worker-c", labels=("linux",), slots=1, status="ready", last_seen=1000):
    return {"name": name, "labels": json.dumps(list(labels)), "slots": slots,
            "status": status, "last_seen": last_seen}


def test_host_fresh_requires_first_heartbeat_and_recent():
    assert not scheduler.host_fresh(host(last_seen=0), now=1000, staleness=30)
    assert scheduler.host_fresh(host(last_seen=990), now=1000, staleness=30)
    assert not scheduler.host_fresh(host(last_seen=900), now=1000, staleness=30)


def test_host_eligible_checks_status_labels_slots():
    spec = {"needs": ["linux"]}
    assert scheduler.host_eligible(host(), spec, 0, 1000, 30)
    assert not scheduler.host_eligible(host(status="draining"), spec, 0, 1000, 30)
    assert not scheduler.host_eligible(host(labels=("windows",)), spec, 0, 1000, 30)
    assert not scheduler.host_eligible(host(), spec, 1, 1000, 30)


def test_retry_generation_requires_protocol_two():
    legacy = host()
    modern = dict(host("modern"), protocol=2)
    first = {"needs": ["linux"]}
    retry = {"needs": ["linux"], "generation": 2}
    assert scheduler.host_eligible(legacy, first, 0, 1000, 30)
    assert not scheduler.host_eligible(legacy, retry, 0, 1000, 30)
    assert scheduler.host_eligible(modern, retry, 0, 1000, 30)
    assert scheduler.pick_host([legacy, modern], retry, {}, 1000, 30)["name"] == "modern"
    pinned = dict(retry, host="worker-c")
    assert scheduler.decide(pinned, [legacy], {}, 1000, 30, "/ws", "j") == {
        "where": "queue"}


def test_service_jobs_require_docker_and_never_fall_back_local():
    native = dict(host(), backend="native")
    docker = dict(host(), backend="docker")
    spec = {"needs": ["linux"], "services": True}
    assert not scheduler.host_eligible(native, spec, 0, 1000, 30)
    assert scheduler.host_eligible(docker, spec, 0, 1000, 30)
    assert scheduler.decide(spec, [native], {}, 1000, 30, "/ws", "j") == {
        "where": "queue"}
    assert scheduler.decide(dict(spec, where="local"), [docker], {}, 1000, 30,
                            "/ws", "j") == {"where": "queue"}
    assert scheduler.decide(spec, [docker], {}, 1000, 30, "/ws", "j")["where"] == "remote"
    assert not scheduler.host_eligible(host(), spec, 0, 1000, 30)


def test_install_jobs_require_docker_and_never_fall_back_local():
    native = dict(host(), backend="native")
    docker = dict(host(), backend="docker")
    capable = dict(docker, inventory=json.dumps({"features": ["docker", "install"]}))
    spec = {"needs": ["linux"], "install": True}
    assert not scheduler.host_eligible(native, spec, 0, 1000, 30)
    assert not scheduler.host_eligible(docker, spec, 0, 1000, 30)
    assert scheduler.host_eligible(capable, spec, 0, 1000, 30)
    assert scheduler.decide(spec, [native], {}, 1000, 30, "/ws", "j") == {
        "where": "queue"}
    assert scheduler.decide(dict(spec, where="local"), [capable], {}, 1000, 30,
                            "/ws", "j") == {"where": "queue"}
    assert scheduler.decide(spec, [capable], {}, 1000, 30, "/ws", "j")["where"] == "remote"
    assert scheduler.decide(spec, [docker], {}, 1000, 30, "/ws", "j") == {"where": "queue"}


def test_host_inventory_and_features_are_tolerant():
    assert scheduler.host_inventory({"inventory": '{"features": ["install"]}'}) == {
        "features": ["install"]}
    assert scheduler.host_inventory({"inventory": "bad"}) == {}
    assert scheduler.host_inventory({"inventory": "[]"}) == {}
    assert scheduler.host_inventory({"inventory": {"features": "install"}}) == {
        "features": "install"}
    assert scheduler.host_features({"inventory": '{"features": ["install", 1, "x"]}'}) == [
        "install", "x"]
    assert scheduler.host_features({}) == []
    assert scheduler.host_features({"inventory": {"features": "install"}}) == []


def test_pick_host_prefers_least_loaded_then_name():
    spec = {"needs": ["linux"]}
    hosts = [host("zeta"), host("alpha")]
    assert scheduler.pick_host(hosts, spec, {}, 1000, 30)["name"] == "alpha"
    assert scheduler.pick_host(hosts, spec, {"alpha": 1}, 1000, 30)["name"] == "zeta"
    assert scheduler.pick_host(hosts, spec, {"alpha": 1, "zeta": 1}, 1000, 30) is None


def test_pick_host_prefers_least_recently_used_on_ties():
    spec = {"needs": ["linux"]}
    hosts = [host("alpha"), host("zeta")]
    assert scheduler.pick_host(
        hosts, spec, {}, 1000, 30, last_used={"alpha": 20, "zeta": 10})["name"] == "zeta"
    assert scheduler.pick_host(
        hosts, spec, {}, 1000, 30, last_used={"alpha": 10, "zeta": 20})["name"] == "alpha"
    assert scheduler.decide(
        spec, hosts, {}, 1000, 30, "/ws", "j",
        last_used={"alpha": 20, "zeta": 10})["host"] == "zeta"
    # Current load still wins over recency.
    assert scheduler.pick_host(
        hosts, spec, {"alpha": 1}, 1000, 30,
        last_used={"alpha": 0, "zeta": 20})["name"] == "zeta"


def test_decide_local_for_darwin_and_where_local():
    assert scheduler.decide({"needs": ["darwin"]}, [], {}, 1, 30, "/ws", "j") == {"where": "local"}
    assert scheduler.decide({"needs": [], "where": "local"}, [], {}, 1, 30, "/ws", "j") == {"where": "local"}


def test_decide_routes_darwin_to_labeled_host():
    mac = host("mac-worker", labels=("darwin", "macos"))
    got = scheduler.decide({"needs": ["darwin"], "where": "remote"},
                           [host("worker-c"), mac], {}, 1000, 30, "/ws", "bld-mac")
    assert got == {"where": "remote", "host": "mac-worker", "workspace": "/ws/bld-mac"}
    assert scheduler.decide({"needs": ["darwin"], "where": "remote"},
                            [host("worker-c")], {}, 1000, 30, "/ws", "j") == {"where": "queue"}


def test_decide_remote_and_queue():
    got = scheduler.decide({"needs": ["linux"]}, [host()], {}, 1000, 30, "/ws/", "bld-1")
    assert got == {"where": "remote", "host": "worker-c", "workspace": "/ws/bld-1"}
    assert scheduler.decide({"needs": ["linux"]}, [], {}, 1000, 30, "/ws", "j") == {
        "where": "local"}
    assert scheduler.decide({"needs": ["linux"], "where": "remote"}, [], {}, 1000, 30,
                            "/ws", "j") == {"where": "queue"}


def test_expiry_update_live_lease_is_none():
    job = {"state": "running", "lease_until": 100, "attempts": 0}
    assert scheduler.expiry_update(job, now=50) is None


def test_expiry_update_requeues_once_then_fails():
    job = {"state": "running", "lease_until": 10, "attempts": 0}
    first = scheduler.expiry_update(job, now=100)
    assert first == {"state": "ready", "attempts": 1, "lease_until": 0}
    job["attempts"] = 1
    second = scheduler.expiry_update(job, now=100)
    assert second["state"] == "failed"
    assert second["attempts"] == 2
    assert "lost lease" in second["error"]


def test_expiry_update_ignores_terminal_states():
    assert scheduler.expiry_update({"state": "done", "lease_until": 0, "attempts": 0}, 100) is None


def test_host_eligible_rejects_stale_host():
    assert not scheduler.host_eligible(host(last_seen=900), {"needs": ["linux"]}, 0, 1000, 30)


def test_host_active_requires_ready_and_fresh():
    assert not scheduler.host_active(host(last_seen=0), 1000, 30)
    assert scheduler.host_active(host(last_seen=990), 1000, 30)
    assert scheduler.host_active(host(last_seen=990), 1000, 30)
    assert not scheduler.host_active(host(last_seen=900), 1000, 30)
    assert not scheduler.host_active(host(status="draining"), 1000, 30)


def test_decide_uses_host_workspace_root():
    h = dict(host(), workspace_root="/srv/dispatch/ws")
    got = scheduler.decide({"needs": ["linux"]}, [h], {}, 1000, 30, "/default", "bld-9")
    assert got["workspace"] == "/srv/dispatch/ws/bld-9"


def test_requested_host_restricts_placement():
    spec = {"needs": ["linux"], "host": "worker-c"}
    hosts = [host("worker-a"), host("worker-c")]
    assert not scheduler.host_eligible(host("worker-a"), spec, 0, 1000, 30)
    assert scheduler.pick_host(hosts, spec, {}, 1000, 30)["name"] == "worker-c"
    assert scheduler.pick_host([host("worker-a")], spec, {}, 1000, 30) is None
    assert scheduler.decide(spec, hosts, {}, 1000, 30, "/ws", "bld-1") == {
        "where": "remote", "host": "worker-c", "workspace": "/ws/bld-1"}
    assert scheduler.decide(spec, [host("worker-a")], {}, 1000, 30, "/ws", "bld-1") == {
        "where": "remote", "host": "worker-a", "workspace": "/ws/bld-1"}


def test_decide_falls_back_local_when_no_live_hosts():
    assert scheduler.decide({"needs": ["linux"]}, [], {}, 1000, 30, "/ws", "j") == {
        "where": "local"}
    assert scheduler.decide({"needs": ["linux"]}, [host(last_seen=900)], {}, 1000, 30,
                            "/ws", "j") == {"where": "local"}


def test_decide_fresh_draining_host_falls_back_local():
    assert scheduler.decide({"needs": ["linux"]}, [host(status="draining")], {}, 1000, 30,
                            "/ws", "j") == {"where": "local"}


def test_decide_remote_queues_when_no_live_hosts():
    assert scheduler.decide({"needs": ["linux"], "where": "remote"}, [], {}, 1000, 30,
                            "/ws", "j") == {"where": "queue"}


def test_decide_busy_live_host_falls_back_local():
    spec = {"needs": ["linux"]}
    assert scheduler.decide(spec, [host()], {"worker-c": 1}, 1000, 30, "/ws", "j") == {
        "where": "local"}
    assert scheduler.decide(dict(spec, where="remote"), [host()], {"worker-c": 1},
                            1000, 30, "/ws", "j") == {"where": "queue"}


def test_decide_stale_requested_host_reroutes_to_live_host():
    spec = {"needs": ["linux"], "host": "worker-c"}
    hosts = [host("worker-c", last_seen=900), host("worker-a")]
    assert scheduler.decide(spec, hosts, {}, 1000, 30, "/ws", "bld-1") == {
        "where": "remote", "host": "worker-a", "workspace": "/ws/bld-1"}


def test_decide_stale_requested_host_without_live_falls_back_local():
    spec = {"needs": ["linux"], "host": "worker-c"}
    assert scheduler.decide(spec, [host("worker-c", last_seen=900)], {}, 1000, 30,
                            "/ws", "j") == {"where": "local"}


def test_decide_draining_requested_host_still_queues():
    spec = {"needs": ["linux"], "host": "worker-c"}
    assert scheduler.decide(spec, [host("worker-c", status="draining")], {}, 1000, 30,
                            "/ws", "j") == {"where": "queue"}


def test_decide_live_pinned_busy_host_queues():
    spec = {"needs": ["linux"], "host": "worker-c"}
    assert scheduler.decide(spec, [host("worker-c")], {"worker-c": 1}, 1000, 30,
                            "/ws", "j") == {"where": "queue"}


def test_repo_busy_and_pick_host_skips_busy_repo():
    jobs = [{"state": "running", "host": "worker-c", "repo": "engine"},
            {"state": "done", "host": "worker-c", "repo": "my-app"}]
    assert scheduler.repo_busy(jobs, "worker-c") == {"engine"}
    hosts = [host("worker-c")]
    spec = {"needs": ["linux"], "repo": "engine"}
    assert scheduler.pick_host(hosts, spec, {}, 1000, 30, {"worker-c": {"engine"}}) is None
    assert scheduler.pick_host(hosts, spec, {}, 1000, 30, {"worker-c": {"my-app"}})["name"] == "worker-c"
    got = scheduler.decide({"needs": ["linux"], "repo": "engine"}, hosts, {}, 1000, 30,
                           "/ws", "bld-1", {"worker-c": {"engine"}})
    assert got == {"where": "local"}
    got = scheduler.decide({"needs": ["linux"], "repo": "engine", "where": "remote"},
                           hosts, {}, 1000, 30, "/ws", "bld-1", {"worker-c": {"engine"}})
    assert got == {"where": "queue"}


def test_stale_update_only_fails_old_pre_execution_jobs():
    assert scheduler.stale_update({"state": "running", "updated": 1}, 100, 10) is None
    assert scheduler.stale_update({"state": "queued", "updated": 95}, 100, 10) is None
    stale = scheduler.stale_update({"state": "queued", "updated": 1}, 100, 10)
    assert stale["state"] == "failed" and "stale" in stale["error"]
