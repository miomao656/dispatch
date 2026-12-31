"""Pre-submit checks: Android SDK requirements, plan advice, and worker preflight."""
import os
import re

from . import profile, scheduler
from .profile import android_sdk_command, install_image_tag

KNOWN_IMAGE_PLATFORMS = {
    "dispatch-android-sdk:37": {"platforms;android-36", "platforms;android-37.0"},
    "ghcr.io/cirruslabs/android-sdk:36": {"platforms;android-36"},
}

_COMPILE_SDK_RE = re.compile(r"\bcompileSdk(?:\s*=\s*|\s+)(\d+)\b")
_COMPILE_SDK_MINOR_RE = re.compile(r"\bcompileSdkMinor\s*=\s*(\d+)\b")
_SKIP_DIRS = {".git", ".gradle", ".idea", "build", "node_modules", "out", "Pods"}


def _read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def android_sdk_requirement(repo, workdir="."):
    """Return the Android platform required by Gradle compileSdk settings, or None."""
    base = os.path.abspath(os.path.join(repo, workdir or "."))
    if not os.path.isdir(base):
        return None
    candidates = []
    for dirpath, dirnames, filenames in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > 2:
            dirnames[:] = []
            continue
        dirnames[:] = [name for name in dirnames
                       if name not in _SKIP_DIRS and not name.startswith(".")]
        for filename in ("build.gradle.kts", "build.gradle"):
            if filename in filenames:
                candidates.append(os.path.join(dirpath, filename))
    for path in sorted(candidates):
        text = _read_text(path)
        major = _COMPILE_SDK_RE.search(text)
        if not major:
            continue
        minor = _COMPILE_SDK_MINOR_RE.search(text)
        major_version = int(major.group(1))
        minor_version = int(minor.group(1)) if minor else 0
        if minor_version:
            platform = "platforms;android-%d.%d" % (major_version, minor_version)
        elif major_version >= 37:
            platform = "platforms;android-%d.0" % major_version
        else:
            platform = "platforms;android-%d" % major_version
        return {
            "platform": platform,
            "compile_sdk": major_version,
            "minor": minor_version,
            "file": os.path.relpath(path, base),
        }
    return None


def plan_advice(repo, plan):
    """Warn when a Gradle compileSdk requirement is not covered by the plan/image."""
    requirement = android_sdk_requirement(repo, plan.get("workdir", "."))
    if not requirement:
        return []
    platform = requirement["platform"]
    install_text = "\n".join(plan.get("install") or [])
    if platform in install_text:
        return []
    image = plan.get("image") or ""
    known = KNOWN_IMAGE_PLATFORMS.get(image)
    if known is None or platform in known:
        return []
    command = android_sdk_command([platform])
    return [{
        "kind": "android_sdk",
        "severity": "warning",
        "message": ("Plan compiles against %s (%s) but image %s only ships %s."
                    % (platform, requirement["file"], image,
                       ", ".join(sorted(known)))),
        "suggested_install": [command],
        "hint": ("Add `android_sdk: [\"%s\"]` (or install: [\"%s\"]) to the plan, "
                 "or use an image that already ships it." % (platform, command)),
    }]


def preflight_plan(plan, hosts):
    """Report which workers can run *plan* and whether its images are cached there."""
    needs = set(plan.get("needs") or [])
    install = plan.get("install") or []
    services = plan.get("services") or []
    image = plan.get("image") or ""
    env = plan.get("env") or {}
    candidates = []
    for host in hosts:
        if not isinstance(host, dict):
            continue
        name = str(host.get("name") or "")
        status = str(host.get("status") or "unknown")
        backend = str(host.get("backend") or "native")
        labels = set(host.get("labels") or [])
        features = set(scheduler.host_features(host))
        reasons = []
        if status != "ready":
            reasons.append("worker is %s" % status)
        missing = sorted(needs - labels)
        if missing:
            reasons.append("missing labels: " + ", ".join(missing))
        if (install or services) and backend != "docker":
            reasons.append("requires a Docker worker")
        if install and "install" not in features:
            reasons.append("agent lacks install support (upgrade to 2.5.0+)")
        images = {}
        for entry in host.get("images") or []:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                images[entry["name"]] = entry
        base = images.get(image)
        if base is None and image and ":" not in image:
            base = images.get(image + ":latest")
        base_ready = base is not None
        base_id = base.get("id") if base else None
        if image and not base_ready:
            reasons.append("image not found: %s" % image)
        derived = None
        derived_ready = False
        if install and base_ready and base_id:
            derived = install_image_tag(base_id, install, env)
            derived_ready = derived in images
        candidates.append({
            "host": name,
            "status": status,
            "backend": backend,
            "agent_version": str(host.get("agent_version") or ""),
            "eligible": not reasons,
            "reasons": reasons,
            "base_image_ready": base_ready,
            "base_image_id": base_id,
            "derived_image": derived,
            "derived_image_ready": derived_ready,
        })
    eligible = [candidate["host"] for candidate in candidates if candidate["eligible"]]
    derived_tags = sorted({candidate["derived_image"] for candidate in candidates
                           if candidate["derived_image"]})
    return {
        "eligible": bool(eligible),
        "eligible_hosts": eligible,
        "hosts": candidates,
        "derived_image": derived_tags[0] if derived_tags else None,
    }


def _find_project(repo):
    base = os.path.abspath(repo)
    candidates = ["."]
    try:
        for name in sorted(os.listdir(base)):
            path = os.path.join(base, name)
            if (os.path.isdir(path) and name not in _SKIP_DIRS
                    and not name.startswith(".")):
                candidates.append(name)
    except OSError:
        return None
    for directory in candidates:
        path = os.path.join(base, directory)
        for adapter in sorted(profile.ADAPTERS):
            markers = profile.ADAPTERS[adapter]["markers"]
            if any(os.path.isfile(os.path.join(path, marker)) for marker in markers):
                return adapter, directory
    return None


def build_init_plan(repo):
    """Detect a project and return a starter schema-2 build plan, or None."""
    found = _find_project(repo)
    if found is None:
        return None
    adapter, directory = found
    defaults = profile.ADAPTERS[adapter]
    plan = {
        "schema": 2,
        "adapter": adapter,
        "image": defaults["image"],
    }
    workdir = "." if directory == "." else directory
    if workdir != ".":
        plan["workdir"] = workdir
    if adapter == "gradle":
        requirement = android_sdk_requirement(repo, workdir)
        if requirement:
            major = requirement["compile_sdk"]
            if major >= 37 and plan["image"] == profile.DEFAULT_IMAGES["gradle"]:
                plan["image"] = "dispatch-android-sdk:37"
            known = KNOWN_IMAGE_PLATFORMS.get(plan["image"], set())
            if requirement["platform"] not in known:
                plan["android_sdk"] = [requirement["platform"]]
    plan["cmd"] = list(defaults["cmd"])
    plan["cache"] = list(defaults["cache"])
    plan["needs"] = ["linux"]
    plan["where"] = "remote"
    plan["timeout_s"] = defaults["timeout_s"]
    return plan
