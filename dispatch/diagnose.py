"""Classify failed jobs and suggest concrete next steps (pure, no I/O)."""
import json
import re

from .profile import android_sdk_command

_SDK_PACKAGE_RE = re.compile(
    r"(platforms;android-[0-9]+(?:\.[0-9]+)?|build-tools;[0-9]+(?:\.[0-9]+)*"
    r"|platform-tools|cmdline-tools;latest)")
_MISSING_IMAGE_RE = re.compile(
    r"Unable to find image|pull access denied|No such image|image .* not found",
    re.IGNORECASE)
_OOM_RE = re.compile(
    r"out of memory|OOMKilled|Cannot allocate memory|MemoryError", re.IGNORECASE)
_TEST_CMD_RE = re.compile(
    r"pytest|vitest|jest|\btest\b|\btests\b|UnitTest|AndroidTest|Test\b",
    re.IGNORECASE)


def _command_text(job):
    raw = job.get("cmd") or ""
    if isinstance(raw, list):
        return " ".join(str(part) for part in raw)
    if isinstance(raw, str):
        try:
            parts = json.loads(raw)
        except ValueError:
            parts = [raw]
        if isinstance(parts, list):
            return " ".join(str(part) for part in parts)
        return str(parts)
    return str(raw)


def diagnose_failure(job):
    """Return {kind, summary, hint[, install]} for a failed/cancelled job, else None."""
    state = job.get("state")
    if state not in ("failed", "cancelled"):
        return None
    if state == "cancelled":
        return {"kind": "cancelled", "summary": "Job was cancelled",
                "hint": "Submit the job again when ready."}
    logs = job.get("logs") or ""
    error = job.get("error") or ""
    exit_code = job.get("exit_code")
    text = logs + "\n" + error
    job_id = job.get("id") or "<job-id>"
    if ("SDK directory is not writable" in text
            or "Failed to install the following SDK components" in text):
        match = _SDK_PACKAGE_RE.search(text)
        package = match.group(1) if match else "platforms;android-37.1"
        command = android_sdk_command([package])
        return {
            "kind": "environment",
            "summary": "Missing Android SDK component %s" % package,
            "hint": ("Install %s with the plan's install field, or run "
                     "`dispatch retry %s --fix`." % (package, job_id)),
            "install": [command],
        }
    lowered = text.lower()
    if (("unable to find image" in lowered or "pull access denied" in lowered
         or "no such image" in lowered or ("image" in lowered and "not found" in lowered))
            and _MISSING_IMAGE_RE.search(text)):
        return {
            "kind": "environment",
            "summary": "Worker image is missing",
            "hint": ("Build or load the image on the worker, check "
                     "`dispatch images` / `dispatch explain`, then retry."),
        }
    if ("dependency install failed" in text
            or "could not inspect base image" in text
            or "could not commit dependency image" in text):
        return {
            "kind": "environment",
            "summary": "Dependency install step failed",
            "hint": ("Inspect the install step in the log, fix the plan's install "
                     "commands, then retry."),
        }
    if exit_code == 137 or (("out of memory" in lowered or "oomkilled" in lowered
                              or "cannot allocate memory" in lowered
                              or "memoryerror" in lowered)
                             and _OOM_RE.search(text)):
        return {
            "kind": "resource",
            "summary": "Job ran out of memory",
            "hint": "Increase memory_mb or reduce parallelism, then retry.",
        }
    if exit_code == 124 or "job timed out" in text:
        return {
            "kind": "timeout",
            "summary": "Job timed out",
            "hint": ("Increase timeout_s or split the job; check whether a build "
                     "step is hung."),
        }
    if (str(error).startswith("infra:") or "worker lost lease" in str(error)
            or str(error).startswith("stale:") or "agent error:" in logs):
        return {
            "kind": "infra",
            "summary": "Worker or infrastructure failure",
            "hint": ("Retry; if it repeats, check `dispatch hosts` and "
                     "`dispatch doctor`."),
        }
    is_test = bool(_TEST_CMD_RE.search(_command_text(job)))
    label = "Tests failed" if is_test else "Build failed"
    summary = label if exit_code is None else "%s (exit %s)" % (label, exit_code)
    return {
        "kind": "test" if is_test else "build",
        "summary": summary,
        "hint": ("Inspect the log tail for the failing %s step."
                 % ("test" if is_test else "build")),
    }
