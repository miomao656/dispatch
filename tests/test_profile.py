import json

import pytest

from dispatch import profile


def test_strip_comment_handles_quotes_and_escapes():
    assert profile._strip_comment('a = "x # y" # comment') == 'a = "x # y" '
    assert profile._strip_comment('a = "x \\" # y"') == 'a = "x \\" # y"'
    assert profile._strip_comment("a = 1 # comment") == "a = 1 "


def test_parse_value_types_and_errors():
    assert profile._parse_value("true", "x") is True
    assert profile._parse_value("false", "x") is False
    assert profile._parse_value("3", "x") == 3
    assert profile._parse_value("3.5", "x") == 3.5
    assert profile._parse_value('["a", "b"]', "x") == ["a", "b"]
    assert profile._parse_value('{"A": "x"}', "x") == {"A": "x"}
    assert profile._parse_value('"hello"', "x") == "hello"
    with pytest.raises(profile.ProfileError, match="has no value"):
        profile._parse_value("", "x")
    for raw in ("not-a-value", '"unterminated'):
        with pytest.raises(profile.ProfileError, match="invalid value"):
            profile._parse_value(raw, "x")


def test_check_rejects_invalid_values():
    bad = [
        ("image", ""), ("where", "bad"), ("host", ""),
        ("cmd", []), ("cmd", ["x", 1]), ("cache", "x"),
        ("artifacts", [1]), ("needs", [""]),
        ("install", "x"), ("install", [1]), ("install", [""]),
        ("install", ["x\x00y"]), ("install", ["x" * 8193]),
        ("install", ["x"] * 33),
        ("timeout_s", 0), ("timeout_s", True), ("memory_mb", -1),
        ("cpus", 0), ("cpus", "1"),
    ]
    for key, value in bad:
        with pytest.raises(profile.ProfileError):
            profile._check(key, value)
    assert profile._check("where", "remote") == "remote"
    assert profile._check("cpus", 2) == 2


def test_load_profile_valid_missing_and_invalid(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert profile.load_profile(repo) == {}
    (repo / ".dispatch.toml").write_text(
        '# comment\nimage = "engine-ci:1.100.1"\ncmd = ["cargo", "test"]\n'
        'cache = ["target=rust-target"]\nwhere = "remote"\ntimeout_s = 900\n'
        'cpus = 2.5\nmemory_mb = 4096\nartifacts = ["junit.xml"]\n'
        'needs = ["linux"]\nhost = "worker-c" # inline\n')
    assert profile.load_profile(repo)["image"] == "engine-ci:1.100.1"
    (repo / ".dispatch.toml").write_text("image = nope\n")
    with pytest.raises(profile.ProfileError, match="invalid value"):
        profile.load_profile(repo)
    (repo / ".dispatch.toml").write_text("unknown = 1\n")
    with pytest.raises(profile.ProfileError, match="unknown key"):
        profile.load_profile(repo)
    (repo / ".dispatch.toml").write_text("image\n")
    with pytest.raises(profile.ProfileError, match="expected key"):
        profile.load_profile(repo)


def test_detect_projects_and_missing(tmp_path):
    (tmp_path / "Cargo.toml").write_text("")
    assert profile._detect(tmp_path)["image"] == "engine-ci:1.100.1"
    (tmp_path / "Cargo.toml").unlink()
    (tmp_path / "gradlew").write_text("")
    assert profile._detect(tmp_path)["image"] == "ghcr.io/cirruslabs/android-sdk:36"
    (tmp_path / "gradlew").unlink()
    (tmp_path / "pytest.ini").write_text("")
    assert profile._detect(tmp_path)["image"] == "python:3.14-slim"
    (tmp_path / "pytest.ini").unlink()
    (tmp_path / "pyproject.toml").write_text("")
    assert profile._detect(tmp_path)["cmd"][0] == "python3"
    (tmp_path / "pyproject.toml").unlink()
    (tmp_path / "package.json").write_text("{}")
    assert profile._detect(tmp_path)["cmd"] == ["npm", "test"]
    (tmp_path / "package.json").unlink()
    with pytest.raises(profile.ProfileError, match="no .dispatch.toml"):
        profile._detect(tmp_path)


def test_infer_image():
    assert profile.infer_image([]) is None
    assert profile.infer_image(["/usr/bin/cargo", "test"]) == "engine-ci:1.100.1"
    assert profile.infer_image(["python3", "-m", "pytest"]) == "python:3.14-slim"
    assert profile.infer_image(["npm", "test"]) == "node:24-bookworm"
    assert profile.infer_image(["./gradlew", "test"]) == "ghcr.io/cirruslabs/android-sdk:36"
    assert profile.infer_image(["unknown"]) is None


def test_parse_caches():
    assert profile.parse_caches(None) == []
    assert profile.parse_caches(["target=rust-target"]) == [
        {"path": "target", "key": "rust-target"}]
    for bad in (["noequals"], ["=k"], ["p="], [1]):
        with pytest.raises(profile.ProfileError, match="PATH=KEY"):
            profile.parse_caches(bad)


def test_resolve_overrides_profile_and_detection(tmp_path):
    (tmp_path / "Cargo.toml").write_text("")
    out = profile.resolve(tmp_path)
    assert out["cmd"] == ["cargo", "test", "--workspace"]
    assert out["image"] == "engine-ci:1.100.1"
    assert out["caches"] == [{"path": "target", "key": "rust-target"}]
    assert out["where"] == "auto"
    assert out["timeout"] == 1800
    assert out["needs"] == []
    assert out["host"] is None
    assert out["artifacts"] == []
    assert out["cpus"] is None and out["memory_mb"] is None
    assert profile.resolve(
        tmp_path, cmd=["pytest"], image="auto", where="remote", host="worker-c",
        timeout_s=10, caches=[{"path": "x", "key": "y"}], artifacts=["a"],
        needs=["linux"], cpus=2, memory_mb=512, default_needs=["linux"]) == {
        "cmd": ["pytest"], "image": "python:3.14-slim", "where": "remote",
        "host": "worker-c", "timeout": 10, "caches": [{"path": "x", "key": "y"}],
        "artifacts": ["a"], "needs": ["linux"], "cpus": 2, "memory_mb": 512,
        "adapter": None, "source": "none", "schema": 1, "setup": [],
        "install": [], "android_sdk": [], "apt": [],
        "workdir": ".", "test_summary": None, "env": {}, "services": [],
    }


def test_gradle_adapter_defaults_to_persistent_cache(tmp_path):
    (tmp_path / "gradlew").write_text("")
    out = profile.resolve(tmp_path)
    assert out["adapter"] == "gradle"
    assert out["caches"] == [{"path": ".gradle-user", "key": "gradle-user"}]
    assert out["env"] == {"GRADLE_USER_HOME": ".gradle-user"}
    custom = profile.resolve(
        tmp_path, caches=[{"path": "x", "key": "y"}], env={"GRADLE_USER_HOME": "/custom"})
    assert custom["caches"] == [{"path": "x", "key": "y"}]
    assert custom["env"] == {"GRADLE_USER_HOME": "/custom"}
    project = tmp_path / "project"
    (project / ".dispatch").mkdir(parents=True)
    (project / ".dispatch" / "build.json").write_text(json.dumps({
        "schema": 2, "adapter": "gradle", "workdir": "androidApp",
        "env": {"EXTRA": "1"}}))
    (project / "gradlew").write_text("")
    planned = profile.resolve(project)
    assert planned["env"] == {"EXTRA": "1", "GRADLE_USER_HOME": "../.gradle-user"}


def test_resolve_profile_and_errors(tmp_path):
    (tmp_path / ".dispatch.toml").write_text(
        'image = "custom"\ncmd = ["x"]\nwhere = "local"\ntimeout_s = 5\n')
    out = profile.resolve(tmp_path, default_where="remote", default_timeout=100)
    assert out["cmd"] == ["x"] and out["image"] == "custom"
    assert out["where"] == "local" and out["timeout"] == 5
    with pytest.raises(profile.ProfileError, match="no cmd"):
        profile.resolve(tmp_path, cmd=[])
    with pytest.raises(profile.ProfileError, match="cmd must be an array"):
        profile.resolve(tmp_path, cmd="pytest")
    auto = tmp_path / "auto"
    auto.mkdir()
    (auto / ".dispatch.toml").write_text('image = "auto"\ncmd = ["unknown"]\n')
    with pytest.raises(profile.ProfileError, match="no image"):
        profile.resolve(auto)
    with pytest.raises(profile.ProfileError, match="where must be"):
        profile.resolve(tmp_path, where="bad")


def test_adapters_registry_and_explain_metadata(tmp_path):
    (tmp_path / "go.mod").write_text("")  # not an adapter marker
    for marker, adapter in (("Cargo.toml", "cargo"), ("gradlew", "gradle"),
                            ("pytest.ini", "pytest"), ("package.json", "node")):
        (tmp_path / marker).write_text("")
        assert profile.detect_adapter(tmp_path) == adapter
        (tmp_path / marker).unlink()
    assert profile.detect_adapter(tmp_path) is None


def test_build_json_plan_adapter_and_setup_workdir(tmp_path):
    (tmp_path / "Cargo.toml").write_text("")
    plan = {
        "schema": 2, "adapter": "cargo", "workdir": "crates/engine",
        "setup": ["echo setup"], "cmd": ["cargo", "test", "-q"],
        "test_summary": "junit", "artifacts": ["junit.xml"],
    }
    (tmp_path / ".dispatch").mkdir()
    (tmp_path / ".dispatch" / "build.json").write_text(json.dumps(plan))
    out = profile.resolve(tmp_path, default_where="remote", default_timeout=1800)
    assert out["source"] == "build.json" and out["adapter"] == "cargo"
    assert out["schema"] == 2 and out["test_summary"] == "junit"
    assert out["workdir"] == "crates/engine"
    assert out["cmd"][0] == "sh" and "cd crates/engine" in out["cmd"][2]
    assert "echo setup" in out["cmd"][2] and "exec cargo test -q" in out["cmd"][2]
    assert out["caches"] == [{"path": "target", "key": "rust-target"}]
    # workdir/setup are folded into a shell command only when needed
    assert profile._effective_cmd(["echo", "x"], [], ".") == ["echo", "x"]


def test_install_commands_are_validated_and_resolved(tmp_path):
    assert profile.clean_install([]) == []
    assert profile.clean_install(["apt-get update", "sdkmanager x"]) == [
        "apt-get update", "sdkmanager x"]
    for bad in ("x", [1], [""], [" "], ["x\x00y"], ["x" * 8193], ["x"] * 33):
        with pytest.raises(profile.ProfileError):
            profile.clean_install(bad)
    (tmp_path / ".dispatch").mkdir()
    plan = {"schema": 2, "cmd": ["echo", "ok"], "image": "img",
            "install": ["apt-get update && apt-get install -y jq"]}
    (tmp_path / ".dispatch" / "build.json").write_text(json.dumps(plan))
    resolved = profile.resolve(tmp_path)
    assert resolved["install"] == ["apt-get update && apt-get install -y jq"]
    assert profile.resolve(tmp_path, install=[])["install"] == []
    redacted = profile.redact_plan(resolved)
    assert redacted["install"] == resolved["install"]


def test_install_presets_compile_validate_and_override(tmp_path):
    assert profile.android_sdk_command(["platforms;android-37.1"]) == (
        "/opt/android-sdk-linux/cmdline-tools/latest/bin/sdkmanager "
        "--sdk_root=/opt/android-sdk-linux --install 'platforms;android-37.1'")
    assert profile.android_sdk_command(
        ["platforms;android-37.1", "build-tools;37.0.0"]).endswith(
        "--install 'platforms;android-37.1' 'build-tools;37.0.0'")
    assert profile.apt_command(["jq", "ca-certificates"]) == (
        "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "--no-install-recommends jq ca-certificates")
    bad_android = ["platforms;android-37.1;rm", "platforms;android-x", "not-a-package",
                   ["platforms;android-37.1", 1], ["platforms;android-37.1"] * 17, "x"]
    for bad in bad_android:
        with pytest.raises(profile.ProfileError):
            profile.clean_android_sdk(bad)
    bad_apt = [["Bad"], ["a b"], ["a", 1], ["jq"] * 33, "jq"]
    for bad in bad_apt:
        with pytest.raises(profile.ProfileError):
            profile.clean_apt(bad)
    assert profile._check("android_sdk", ["platforms;android-37.1"]) == [
        "platforms;android-37.1"]
    assert profile._check("apt", ["jq"]) == ["jq"]
    (tmp_path / ".dispatch").mkdir()
    plan = {
        "schema": 2, "cmd": ["echo", "ok"], "image": "img",
        "install": ["echo base"],
        "android_sdk": ["platforms;android-37.1", "build-tools;37.0.0"],
        "apt": ["jq"],
    }
    (tmp_path / ".dispatch" / "build.json").write_text(json.dumps(plan))
    resolved = profile.resolve(tmp_path)
    assert resolved["android_sdk"] == ["platforms;android-37.1", "build-tools;37.0.0"]
    assert resolved["apt"] == ["jq"]
    assert resolved["install"] == [
        "echo base",
        profile.android_sdk_command(["platforms;android-37.1", "build-tools;37.0.0"]),
        profile.apt_command(["jq"]),
    ]
    override = profile.resolve(tmp_path, install=["echo override"])
    assert override["install"] == ["echo override"]
    assert profile.redact_plan(resolved)["android_sdk"] == ["platforms;android-37.1", "build-tools;37.0.0"]


def test_install_image_tag_is_stable_and_env_sensitive():
    tag = profile.install_image_tag("sha256:base", ["echo one"], {"A": "1"})
    assert tag.startswith("dispatch-deps:") and len(tag) == len("dispatch-deps:") + 16
    assert tag == profile.install_image_tag("sha256:base", ["echo one"], {"A": "1"})
    assert tag != profile.install_image_tag("sha256:other", ["echo one"], {"A": "1"})
    assert tag != profile.install_image_tag("sha256:base", ["echo two"], {"A": "1"})
    assert tag != profile.install_image_tag("sha256:base", ["echo one"], {"A": "2"})


def test_build_json_validation_errors(tmp_path):
    (tmp_path / ".dispatch").mkdir()
    path = tmp_path / ".dispatch" / "build.json"
    path.write_text("{bad")
    with pytest.raises(profile.ProfileError, match="invalid JSON"):
        profile.resolve(tmp_path)
    for payload, match in (("[]", "JSON object"), ('{"schema": 1}', "schema must be 2"),
                           ('{"schema": 2, "nope": 1}', "unknown key"),
                           ('{"schema": 2, "cmd": []}', "cmd must not be empty")):
        path.write_text(payload)
        with pytest.raises(profile.ProfileError, match=match):
            profile.resolve(tmp_path)


def test_unknown_adapter_and_workdir_errors(tmp_path):
    (tmp_path / ".dispatch.toml").write_text('adapter = "custom"\ncmd = ["echo", "ok"]\nimage = "img"\n')
    out = profile.resolve(tmp_path)
    assert out["adapter"] == "custom" and out["source"] == "dispatch.toml"
    (tmp_path / ".dispatch.toml").write_text('adapter = "custom"\n')
    with pytest.raises(profile.ProfileError, match="unknown adapter"):
        profile.resolve(tmp_path)
    (tmp_path / ".dispatch.toml").write_text('cmd = ["echo", "ok"]\nimage = "img"\nworkdir = "../x"\n')
    with pytest.raises(profile.ProfileError, match="stay inside"):
        profile.resolve(tmp_path)
    (tmp_path / ".dispatch.toml").write_text('cmd = ["echo", "ok"]\nimage = "img"\nworkdir = "/abs"\n')
    with pytest.raises(profile.ProfileError, match="relative"):
        profile.resolve(tmp_path)
    (tmp_path / ".dispatch.toml").write_text('cmd = ["echo", "ok"]\nimage = "img"\nworkdir = "."\n')
    assert profile.resolve(tmp_path)["workdir"] == "."


def test_schema_value_and_no_detection_errors(tmp_path):
    (tmp_path / ".dispatch.toml").write_text("schema = 1\n")
    with pytest.raises(profile.ProfileError, match="schema must be 2"):
        profile.load_profile(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(profile.ProfileError, match="no .dispatch.toml and no recognized"):
        profile.resolve(empty)


def test_env_validation_and_inline_toml(tmp_path):
    assert profile.clean_env({"A": "1", "_B": "two"}) == {"A": "1", "_B": "two"}
    for bad in (None, [], "x", {1: "x"}, {"1BAD": "x"}, {"A": 1}, {"A": "x\x00y"},
                {str(index): "x" for index in range(65)}, {"A": "x" * 8193}):
        with pytest.raises(profile.ProfileError):
            profile.clean_env(bad)
    (tmp_path / ".dispatch.toml").write_text(
        'cmd = ["echo", "ok"]\nimage = "img"\nenv = {"A": "inline"}\n')
    assert profile.load_profile(tmp_path)["env"] == {"A": "inline"}


def test_service_validation_and_normalized_plan(tmp_path):
    service = {"name": "postgres", "image": "postgres:18", "ready": ["pg_isready"]}
    assert profile.clean_services([service]) == [
        {"name": "postgres", "image": "postgres:18", "env": {}, "ready": ["pg_isready"]}]
    assert profile.clean_services([dict(service, ready="pg_isready", env={"A": "x"})])[0]["ready"] == "pg_isready"
    bad_services = [
        None, {}, [1],
        [dict(service, extra=True)],
        [{"name": "postgres", "image": "postgres:18"}],
        [dict(service, name="Bad")],
        [service, service],
        [dict(service, image=1)],
        [dict(service, image="bad image")],
        [dict(service, env={"A": 1})],
        [dict(service, ready="")],
        [dict(service, ready=[])],
        [dict(service, ready=["ok", ""])],
        [dict(service, ready=1)],
        [dict(service, ready="bad\x00probe")],
        [dict(service, ready=["bad\x00probe"])],
        [dict(service, ready="x" * 4097)],
        [dict(service, ready=["x" * 4097])],
        [dict(service, name="s%d" % index) for index in range(9)],
    ]
    for bad in bad_services:
        with pytest.raises(profile.ProfileError):
            profile.clean_services(bad)
    (tmp_path / ".dispatch").mkdir()
    plan = {"schema": 2, "cmd": ["echo", "ok"], "image": "img",
            "env": {"A": "one"}, "services": [service]}
    (tmp_path / ".dispatch" / "build.json").write_text(json.dumps(plan))
    resolved = profile.resolve(tmp_path)
    assert resolved["env"] == {"A": "one"}
    assert resolved["services"][0]["name"] == "postgres"
    assert profile.resolve(tmp_path, env={"B": "two"}, services=[])["env"] == {"B": "two"}


def test_redact_plan_preserves_original_and_redacts_service_env():
    plan = {"cmd": ["echo"], "env": {"A": "one"},
            "services": [{"name": "db", "image": "postgres:18",
                          "env": {"PASSWORD": "value"}, "ready": "pg_isready"}]}
    redacted = profile.redact_plan(plan)
    assert redacted["env"] == {"A": "<redacted>"}
    assert redacted["services"][0]["env"] == {"PASSWORD": "<redacted>"}
    assert redacted["cmd"] == ["echo"]
    assert plan["env"] == {"A": "one"}
    assert plan["services"][0]["env"] == {"PASSWORD": "value"}
    assert redacted is not plan and redacted["cmd"] is not plan["cmd"]
