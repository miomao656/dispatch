import argparse
import json

from dispatch import cli


def test_cmd_validate_queues_and_prints_job(capsys, monkeypatch):
    (tmp_path := __import__('pathlib').Path(__file__).parent / 'no-repo')  # unused
    args = argparse.Namespace(repo='/tmp/r', image=None, where=None, host=None,
                              timeout=None, wait=False)
    seen = {}

    def run_job(client, repo, cmd, image, **kwargs):
        seen.update(repo=repo, cmd=cmd, image=image, **kwargs)
        return {"id": "bld-1", "state": "ready", "host": "worker-a"}, 202

    monkeypatch.setattr(cli.profile, 'resolve', lambda repo, **kw: {
        "cmd": ["cargo", "test"], "image": "engine-ci:1.100.1", "needs": ["linux"],
        "where": "remote", "caches": [], "timeout": 1800, "host": None,
        "artifacts": [], "cpus": None, "memory_mb": None,
        "env": {"A": "one"}, "services": [{"name": "db"}],
        "install": ["apt-get update"],
    })
    assert cli.cmd_validate(args, lambda *a: (0, {}), run_job_fn=run_job) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == "bld-1" and seen["blocking"] is False
    assert seen["where"] == "remote" and seen["image"] == "engine-ci:1.100.1"
    assert seen["env"] == {"A": "one"} and seen["services"] == [{"name": "db"}]
    assert seen["install"] == ["apt-get update"]


def test_cmd_validate_reports_submit_failure(capsys, monkeypatch):
    args = argparse.Namespace(repo='/tmp/r', image=None, where=None, host=None,
                              timeout=None, wait=True)
    monkeypatch.setattr(cli.profile, 'resolve', lambda repo, **kw: {
        "cmd": ["x"], "image": "i", "needs": [], "where": "remote", "caches": [],
        "timeout": 1, "host": None, "artifacts": [], "cpus": None, "memory_mb": None,
    })
    assert cli.cmd_validate(args, lambda *a: (0, {}),
                            run_job_fn=lambda *a, **k: ({"error": "bad"}, 400)) == 2
    assert "bad" in capsys.readouterr().err


def test_cli_explain_validate_and_images(capsys, tmp_path, monkeypatch):
    (tmp_path / ".dispatch.toml").write_text(
        'cmd = ["echo", "ok"]\nimage = "img"\nenv = {"A": "one"}\n'
        'install = ["apt-get update"]\n'
        'services = [{"name": "db", "image": "postgres:18", '
        '"env": {"PASSWORD": "value"}, "ready": "pg_isready"}]\n')
    assert cli.main(["explain", "--repo", str(tmp_path)], client=lambda *a: (0, {})) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["cmd"] == ["echo", "ok"] and plan["source"] == "dispatch.toml"
    assert plan["env"] == {"A": "<redacted>"}
    assert plan["services"][0]["env"] == {"PASSWORD": "<redacted>"}
    assert plan["install"] == ["apt-get update"]
    monkeypatch.setattr(cli, "_runner_call", lambda *a, **k: ({"id": "bld-2", "state": "ready"}, 202))
    assert cli.main(["validate", "--repo", str(tmp_path)], client=lambda *a: (0, {})) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "bld-2"
    assert cli.main(["images"], client=lambda *a: (0, {})) == 0
    images = json.loads(capsys.readouterr().out)
    assert images["images"]["cargo"] == "engine-ci:1.100.1"
