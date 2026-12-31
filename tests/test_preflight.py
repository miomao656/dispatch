import json
import os

import pytest

from dispatch import preflight, profile


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    return repo


def test_android_sdk_requirement_kts_groovy_and_none(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    assert preflight.android_sdk_requirement(repo) is None
    assert preflight.android_sdk_requirement(repo, "missing") is None
    app = repo / "app"
    app.mkdir()
    (app / "build.gradle.kts").write_text("android {\n compileSdk = 37\n compileSdkMinor = 1\n}\n")
    assert preflight.android_sdk_requirement(repo) == {
        "platform": "platforms;android-37.1", "compile_sdk": 37, "minor": 1,
        "file": "app/build.gradle.kts"}
    (app / "build.gradle.kts").write_text("android { compileSdk 36 }\n")
    assert preflight.android_sdk_requirement(repo)["platform"] == "platforms;android-36"
    (app / "build.gradle.kts").write_text("android { compileSdk = 37 }\n")
    assert preflight.android_sdk_requirement(repo)["minor"] == 0
    (app / "build.gradle.kts").write_text("// no sdk here\n")
    assert preflight.android_sdk_requirement(repo) is None
    # Files under build/.gradle/node_modules and deeper than depth 2 are skipped.
    deep = repo / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "build.gradle.kts").write_text("compileSdk = 99\n")
    node = repo / "node_modules"
    node.mkdir()
    (node / "build.gradle.kts").write_text("compileSdk = 98\n")
    assert preflight.android_sdk_requirement(repo) is None
    # Unreadable/missing files are tolerated.
    assert preflight._read_text(str(repo / "missing.txt")) == ""


def test_plan_advice_covers_known_and_unknown_images(tmp_path):
    repo = _repo(tmp_path)
    app = repo / "androidApp" / "app"
    app.mkdir(parents=True)
    (app / "build.gradle.kts").write_text("compileSdk = 37\ncompileSdkMinor = 1\n")
    base = {"workdir": "androidApp", "image": "dispatch-android-sdk:37", "install": []}
    advice = preflight.plan_advice(repo, base)
    assert len(advice) == 1 and advice[0]["kind"] == "android_sdk"
    assert advice[0]["severity"] == "warning"
    assert advice[0]["suggested_install"] == [
        profile.android_sdk_command(["platforms;android-37.1"])]
    assert "dispatch-android-sdk:37" in advice[0]["message"]
    assert preflight.plan_advice(
        repo, dict(base, install=[profile.android_sdk_command(["platforms;android-37.1"])])) == []
    assert preflight.plan_advice(repo, dict(base, image="custom/image:latest")) == []
    # compileSdk 37.0 is covered by the known 37 image.
    (app / "build.gradle.kts").write_text("compileSdk = 37\n")
    assert preflight.plan_advice(repo, base) == []
    # Unknown compileSdk on the ghcr API-36 image warns.
    (app / "build.gradle.kts").write_text("compileSdk = 38\n")
    warning = preflight.plan_advice(
        repo, dict(base, image="ghcr.io/cirruslabs/android-sdk:36"))
    assert len(warning) == 1 and "platforms;android-38" in warning[0]["message"]
    # No Gradle requirement -> no advice.
    assert preflight.plan_advice(_repo(tmp_path / "other"), base) == []


def test_preflight_plan_reports_eligibility_images_and_derived_cache():
    install = ["echo install"]
    env = {"A": "1"}
    derived = profile.install_image_tag("sha256:base", install, env)
    plan = {
        "image": "img:1", "needs": ["linux"], "install": install, "env": env,
        "services": [],
    }
    hosts = [
        {"name": "ready", "status": "ready", "backend": "docker",
         "labels": ["linux"], "features": ["docker", "install"],
         "images": [{"name": "img:1", "id": "sha256:base"},
                    {"name": derived, "id": "sha256:derived"}]},
        {"name": "no-install-feature", "status": "ready", "backend": "docker",
         "labels": ["linux"], "features": ["docker"],
         "images": [{"name": "img:1", "id": "sha256:base"}]},
        {"name": "native", "status": "ready", "backend": "native",
         "labels": ["linux"], "features": [], "images": []},
        {"name": "missing-image", "status": "ready", "backend": "docker",
         "labels": ["linux"], "features": ["install"], "images": []},
        {"name": "missing-labels", "status": "ready", "backend": "docker",
         "labels": ["windows"], "features": ["install"], "images": []},
        {"name": "draining", "status": "draining", "backend": "docker",
         "labels": ["linux"], "features": ["install"], "images": []},
        {"name": "latest-image", "status": "ready", "backend": "docker",
         "labels": ["linux"], "features": ["install"],
         "images": [{"name": "img:latest", "id": "sha256:latest"}]},
        "not-a-dict",
    ]
    result = preflight.preflight_plan(plan, hosts)
    by_name = {item["host"]: item for item in result["hosts"]}
    assert result["eligible"] is True
    assert result["eligible_hosts"] == ["ready"]
    assert result["derived_image"] == derived
    ready = by_name["ready"]
    assert ready["base_image_ready"] is True and ready["base_image_id"] == "sha256:base"
    assert ready["derived_image"] == derived and ready["derived_image_ready"] is True
    assert "install support" in " ".join(by_name["no-install-feature"]["reasons"])
    assert "Docker worker" in " ".join(by_name["native"]["reasons"])
    assert "image not found: img:1" in by_name["missing-image"]["reasons"]
    assert "missing labels: linux" in by_name["missing-labels"]["reasons"]
    assert "worker is draining" in by_name["draining"]["reasons"]
    latest = by_name["latest-image"]
    assert latest["base_image_ready"] is False
    fallback = preflight.preflight_plan(
        {"image": "img", "needs": [], "install": []},
        [{"name": "h", "status": "ready", "backend": "docker", "labels": [],
          "features": ["install"], "images": [{"name": "img:latest", "id": "sha256:l"}]}])
    assert fallback["eligible_hosts"] == ["h"]
    assert fallback["hosts"][0]["base_image_ready"] is True
    # Without a cached base image id no derived tag can be computed.
    no_base = preflight.preflight_plan(
        {"image": "img:1", "needs": [], "install": install},
        [{"name": "h", "status": "ready", "backend": "docker", "labels": [],
          "features": ["install"], "images": []}])
    assert no_base["derived_image"] is None
    assert preflight.preflight_plan(plan, []) == {
        "eligible": False, "eligible_hosts": [], "hosts": [], "derived_image": None}


def test_build_init_plan_detects_projects_and_gradle_requirements(tmp_path):
    repo = _repo(tmp_path)
    assert preflight.build_init_plan(repo) is None
    app = repo / "androidApp"
    app.mkdir()
    (app / "gradlew").write_text("")
    (app / "app").mkdir()
    (app / "app" / "build.gradle.kts").write_text(
        "android { compileSdk = 37\n compileSdkMinor = 1 }\n")
    plan = preflight.build_init_plan(repo)
    assert plan == {
        "schema": 2,
        "adapter": "gradle",
        "image": "dispatch-android-sdk:37",
        "workdir": "androidApp",
        "android_sdk": ["platforms;android-37.1"],
        "cmd": ["./gradlew", "test"],
        "cache": [".gradle-user=gradle-user"],
        "needs": ["linux"],
        "where": "remote",
        "timeout_s": 1800,
    }
    (app / "app" / "build.gradle.kts").write_text("android { compileSdk = 37 }\n")
    assert "android_sdk" not in preflight.build_init_plan(repo)
    (app / "app" / "build.gradle.kts").write_text("android { compileSdk = 36 }\n")
    plan36 = preflight.build_init_plan(repo)
    assert plan36["image"] == "ghcr.io/cirruslabs/android-sdk:36"
    assert "android_sdk" not in plan36
    # Root-level Cargo project; hidden/node_modules directories are skipped.
    cargo = _repo(tmp_path / "cargo")
    (cargo / "Cargo.toml").write_text("")
    plan = preflight.build_init_plan(cargo)
    assert plan["adapter"] == "cargo" and "workdir" not in plan
    hidden = _repo(tmp_path / "hidden")
    (hidden / "node_modules").mkdir()
    (hidden / "node_modules" / "package.json").write_text("{}")
    assert preflight.build_init_plan(hidden) is None
    hidden2 = _repo(tmp_path / "hidden2")
    (hidden2 / ".hidden").mkdir()
    (hidden2 / ".hidden" / "package.json").write_text("{}")
    assert preflight.build_init_plan(hidden2) is None
    # A listing failure is reported as "not detected" rather than raising.
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(preflight.os, "listdir", lambda path: (_ for _ in ()).throw(OSError("no")))
    assert preflight._find_project(cargo) is None
    monkeypatch.undo()
