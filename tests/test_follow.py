from dispatch import follow


def test_run_follow_emits_submitted_and_result(monkeypatch):
    events, calls = [], []

    def fake_run_job(http, repo, **kwargs):
        calls.append((http, repo, kwargs))
        kwargs["on_submitted"]({"id": "bld-1", "state": "local"})
        return {"id": "bld-1", "state": "done"}, 202

    monkeypatch.setattr(follow.runner, "run_job", fake_run_job)
    spec = {"repo_path": "/repo", "cmd": ["x"], "blocking": True, "wait_seconds": 1}
    assert follow.run_follow(spec, "HTTP", events.append) == 0
    assert calls[0][0] == "HTTP" and calls[0][1] == "/repo"
    assert calls[0][2]["cmd"] == ["x"] and calls[0][2]["blocking"] is True
    assert events == [
        {"type": "submitted", "job": {"id": "bld-1", "state": "local"}},
        {"type": "result", "job": {"id": "bld-1", "state": "done"}, "status": 202},
    ]
    assert "repo_path" not in spec


def test_run_follow_emits_error(monkeypatch):
    def boom(http, repo, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(follow.runner, "run_job", boom)
    events = []
    assert follow.run_follow({"repo_path": "/r"}, "HTTP", events.append) == 125
    assert events == [{"type": "error", "error": "boom"}]
