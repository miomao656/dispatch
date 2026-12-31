import json

import pytest

from dispatch import diagnose, profile


def job(**over):
    base = {
        "id": "bld-1",
        "state": "failed",
        "cmd": json.dumps(["sh", "-c", "./gradlew :app:compileDevelopmentDebugKotlin"]),
        "logs": "",
        "error": None,
        "exit_code": 1,
    }
    base.update(over)
    return base


def test_diagnose_skips_non_terminal_states():
    for state in ("queued", "pending_sync", "ready", "running", "local", "done"):
        assert diagnose.diagnose_failure(job(state=state)) is None


def test_diagnose_cancelled():
    result = diagnose.diagnose_failure(job(state="cancelled"))
    assert result == {
        "kind": "cancelled",
        "summary": "Job was cancelled",
        "hint": "Submit the job again when ready.",
    }


def test_diagnose_android_sdk_missing_offers_install_fix():
    logs = (
        "> Configure project :app\n"
        "Failed to install the following SDK components:\n"
        "      platforms;android-37.1 Android SDK Platform 37.1\n"
        "  The SDK directory is not writable (/opt/android-sdk-linux)\n"
    )
    result = diagnose.diagnose_failure(job(logs=logs))
    assert result["kind"] == "environment"
    assert "platforms;android-37.1" in result["summary"]
    assert "dispatch retry bld-1 --fix" in result["hint"]
    assert result["install"] == [profile.android_sdk_command(["platforms;android-37.1"])]


def test_diagnose_android_sdk_missing_without_package_uses_fallback():
    result = diagnose.diagnose_failure(job(logs="The SDK directory is not writable"))
    assert "platforms;android-37.1" in result["summary"]
    assert result["install"] == [profile.android_sdk_command(["platforms;android-37.1"])]


@pytest.mark.parametrize("logs", [
    "Unable to find image 'busybox:latest' locally",
    "docker: pull access denied for nope",
    "No such image: missing:tag",
    "Error: image 'nope:1' not found",
])
def test_diagnose_missing_worker_image(logs):
    result = diagnose.diagnose_failure(job(logs=logs))
    assert result["kind"] == "environment"
    assert result["summary"] == "Worker image is missing"
    assert "dispatch images" in result["hint"]


@pytest.mark.parametrize("logs", [
    "dependency install failed with exit 2",
    "could not inspect base image foo: boom",
    "could not commit dependency image dispatch-deps:abc: boom",
])
def test_diagnose_dependency_install_failure(logs):
    result = diagnose.diagnose_failure(job(logs=logs))
    assert result["kind"] == "environment"
    assert result["summary"] == "Dependency install step failed"
    assert "install commands" in result["hint"]


def test_diagnose_resource_timeout_infra_and_build_test():
    assert diagnose.diagnose_failure(job(exit_code=137))["kind"] == "resource"
    assert diagnose.diagnose_failure(job(logs="OOMKilled container"))["summary"] == (
        "Job ran out of memory")
    timeout = diagnose.diagnose_failure(job(exit_code=124))
    assert timeout["kind"] == "timeout" and timeout["summary"] == "Job timed out"
    assert diagnose.diagnose_failure(job(logs="agent: job timed out after 5s"))["kind"] == "timeout"
    for over in ({"error": "infra: lost lease twice"},
                 {"error": "stale: no progress for 900s"},
                 {"error": "worker lost lease; rerouting"},
                 {"logs": "agent error: docker missing"}):
        result = diagnose.diagnose_failure(job(**over))
        assert result["kind"] == "infra", over
        assert "dispatch doctor" in result["hint"]
    test_fail = diagnose.diagnose_failure(job(cmd=json.dumps(["pytest", "-q"])))
    assert test_fail["kind"] == "test" and test_fail["summary"] == "Tests failed (exit 1)"
    build_fail = diagnose.diagnose_failure(job())
    assert build_fail["kind"] == "build" and build_fail["summary"] == "Build failed (exit 1)"
    no_exit = diagnose.diagnose_failure(job(exit_code=None, cmd=["make", "all"]))
    assert no_exit["summary"] == "Build failed"
    assert diagnose.diagnose_failure(job(cmd=["sh", "-c", "./gradlew test"]))["kind"] == "test"


def test_diagnose_command_text_variants():
    assert diagnose._command_text({"cmd": ["a", "b"]}) == "a b"
    assert diagnose._command_text({"cmd": '["a", "b"]'}) == "a b"
    assert diagnose._command_text({"cmd": "not-json"}) == "not-json"
    assert diagnose._command_text({"cmd": '"just-a-string"'}) == "just-a-string"
    assert diagnose._command_text({"cmd": 42}) == "42"
    assert diagnose._command_text({}) == ""
