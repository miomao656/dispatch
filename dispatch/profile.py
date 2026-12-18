"""Per-repo dispatch build plans: `.dispatch/build.json`, `.dispatch.toml`,
built-in adapters, and image auto-detection.

The TOML profile is a deliberately small flat subset parsed with the standard
library (no runtime dependencies on Python 3.9+).  The JSON plan supports the
same fields with schema=2.  Unknown keys and malformed values are rejected.
"""
import json
import os
import shlex

DEFAULT_IMAGES = {
    "cargo": "engine-ci:1.100.1",
    "pytest": "python:3.14-slim",
    "node": "node:24-bookworm",
    "gradle": "ghcr.io/cirruslabs/android-sdk:36",
}

ADAPTERS = {
    "cargo": {
        "markers": ("Cargo.toml",),
        "image": DEFAULT_IMAGES["cargo"],
        "cmd": ["cargo", "test", "--workspace"],
        "cache": ["target=rust-target"],
        "timeout_s": 1800,
    },
    "gradle": {
        "markers": ("gradlew",),
        "image": DEFAULT_IMAGES["gradle"],
        "cmd": ["./gradlew", "test"],
        "timeout_s": 1800,
    },
    "pytest": {
        "markers": ("pytest.ini", "tox.ini", "pyproject.toml"),
        "image": DEFAULT_IMAGES["pytest"],
        "cmd": ["python3", "-m", "pytest", "-q"],
    },
    "node": {
        "markers": ("package.json",),
        "image": DEFAULT_IMAGES["node"],
        "cmd": ["npm", "test"],
    },
}

_PROFILE_KEYS = {"schema", "adapter", "image", "cmd", "cache", "setup", "workdir",
                 "where", "timeout_s", "cpus", "memory_mb", "artifacts", "needs",
                 "host", "test_summary"}


class ProfileError(ValueError):
    """Invalid or missing dispatch profile/configuration."""


def _strip_comment(line):
    quoted = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quoted:
            escaped = True
            continue
        if char == '"':
            quoted = not quoted
        elif char == "#" and not quoted:
            return line[:index]
    return line


def _parse_value(raw, key):
    value = raw.strip()
    if not value:
        raise ProfileError("dispatch profile: %s has no value" % key)
    try:
        if value.startswith("["):
            parsed = json.loads(value)
        elif value.startswith('"'):
            parsed = json.loads(value)
        elif value in ("true", "false"):
            parsed = value == "true"
        else:
            parsed = float(value) if "." in value else int(value)
    except (TypeError, ValueError):
        raise ProfileError("dispatch profile: invalid value for %s" % key) from None
    return parsed


def _check(key, value):
    if key in ("image", "adapter", "where", "host", "workdir", "test_summary"):
        if not isinstance(value, str) or not value:
            raise ProfileError("dispatch profile: %s must be a non-empty string" % key)
    elif key in ("cmd", "cache", "artifacts", "needs", "setup"):
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ProfileError("dispatch profile: %s must be an array of non-empty strings" % key)
        if key == "cmd" and not value:
            raise ProfileError("dispatch profile: cmd must not be empty")
    elif key in ("timeout_s", "memory_mb", "schema"):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ProfileError("dispatch profile: %s must be a positive integer" % key)
    elif key == "cpus":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ProfileError("dispatch profile: cpus must be positive")
    if key == "where" and value not in ("auto", "local", "remote"):
        raise ProfileError("dispatch profile: where must be auto, local or remote")
    if key == "schema" and value != 2:
        raise ProfileError("dispatch profile: schema must be 2")
    return value


def load_profile(repo):
    """Return validated values from `.dispatch.toml`, or {} when none exists."""
    path = os.path.join(os.path.abspath(repo), ".dispatch.toml")
    if not os.path.isfile(path):
        return {}
    result = {}
    with open(path, encoding="utf-8") as handle:
        for number, raw in enumerate(handle, 1):
            line = _strip_comment(raw).strip()
            if not line:
                continue
            if "=" not in line:
                raise ProfileError("dispatch profile line %d: expected key = value" % number)
            key, raw_value = (part.strip() for part in line.split("=", 1))
            if key not in _PROFILE_KEYS:
                raise ProfileError("dispatch profile: unknown key %s" % key)
            result[key] = _check(key, _parse_value(raw_value, key))
    return result


def _load_build_plan(repo):
    path = os.path.join(os.path.abspath(repo), ".dispatch", "build.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, ValueError):
        raise ProfileError("build plan: invalid JSON in .dispatch/build.json") from None
    if not isinstance(plan, dict):
        raise ProfileError("build plan: must be a JSON object")
    if plan.get("schema") != 2:
        raise ProfileError("build plan: schema must be 2")
    for key, value in plan.items():
        if key not in _PROFILE_KEYS:
            raise ProfileError("build plan: unknown key %s" % key)
        _check(key, value)
    return plan


def _load_plan(repo):
    build = _load_build_plan(repo)
    if build is not None:
        return build, "build.json"
    profile = load_profile(repo)
    if profile:
        return profile, "dispatch.toml"
    return {}, "none"


def detect_adapter(repo):
    """Return the first built-in adapter whose marker exists in *repo*."""
    root = os.path.abspath(repo)
    for name, spec in ADAPTERS.items():
        if any(os.path.isfile(os.path.join(root, marker)) for marker in spec["markers"]):
            return name
    return None


def _adapter_defaults(name):
    return {key: value for key, value in ADAPTERS[name].items() if key != "markers"}


def _detect(repo):
    name = detect_adapter(repo)
    if name is None:
        raise ProfileError("no .dispatch.toml and no recognized project type; specify cmd and image")
    return _adapter_defaults(name)


def infer_image(cmd):
    """Pick a default worker image from the command's executable name."""
    if not cmd:
        return None
    name = os.path.basename(str(cmd[0])).lower()
    if name == "cargo":
        return DEFAULT_IMAGES["cargo"]
    if name in ("python", "python3", "pytest"):
        return DEFAULT_IMAGES["pytest"]
    if name in ("npm", "npx", "node", "pnpm", "yarn", "vitest"):
        return DEFAULT_IMAGES["node"]
    if name in ("gradle", "gradlew"):
        return DEFAULT_IMAGES["gradle"]
    return None


def parse_caches(entries):
    caches = []
    for entry in entries or []:
        if not isinstance(entry, str) or "=" not in entry:
            raise ProfileError("dispatch profile: cache entries must be PATH=KEY")
        path, key = entry.split("=", 1)
        if not path or not key:
            raise ProfileError("dispatch profile: cache entries must be PATH=KEY")
        caches.append({"path": path, "key": key})
    return caches


def _effective_cmd(cmd, setup, workdir):
    if not setup and workdir in ("", "."):
        return cmd
    script = ["set -e"]
    if workdir not in ("", "."):
        script.append("cd " + shlex.quote(workdir))
    script.extend(setup)
    script.append("exec " + shlex.join(cmd))
    return ["sh", "-c", "; ".join(script)]


def resolve(repo, *, cmd=None, image=None, where=None, host=None, timeout_s=None,
            caches=None, artifacts=None, needs=None, cpus=None, memory_mb=None,
            default_where="auto", default_timeout=600, default_needs=()):
    """Merge explicit overrides, build plan/profile, adapter, and detection.

    Returns runner keyword arguments plus explain metadata (`adapter`, `source`,
    `schema`, `setup`, `workdir`, `test_summary`).
    """
    root = os.path.abspath(repo)
    plan, source = _load_plan(root)
    adapter = plan.get("adapter")
    base = {}
    if adapter:
        if adapter not in ADAPTERS and not plan.get("cmd"):
            raise ProfileError("unknown adapter %s; provide cmd or use one of: %s"
                               % (adapter, ", ".join(sorted(ADAPTERS))))
        if adapter in ADAPTERS:
            base = _adapter_defaults(adapter)
    elif not plan.get("cmd") and cmd is None:
        adapter = detect_adapter(root)
        if adapter is None:
            raise ProfileError("no .dispatch.toml and no recognized project type; specify cmd and image")
        base = _adapter_defaults(adapter)
    selected = {**base, **plan}
    selected_cmd = cmd if cmd is not None else selected.get("cmd")
    if not selected_cmd:
        raise ProfileError("no cmd: pass cmd, add .dispatch.toml, or use a recognized project")
    if not isinstance(selected_cmd, list) or not all(isinstance(part, str) for part in selected_cmd):
        raise ProfileError("cmd must be an array of strings")
    selected_image = image if image is not None else selected.get("image")
    if selected_image in (None, "", "auto"):
        selected_image = infer_image(selected_cmd)
    if not selected_image:
        raise ProfileError("no image: pass image, add .dispatch.toml, or use a recognized command")
    selected_where = where if where is not None else selected.get("where") or default_where
    if selected_where not in ("auto", "local", "remote"):
        raise ProfileError("where must be auto, local or remote")
    selected_needs = needs if needs is not None else selected.get("needs") or list(default_needs)
    selected_caches = parse_caches(selected.get("cache")) if caches is None else caches
    selected_setup = selected.get("setup", [])
    selected_workdir = selected.get("workdir", ".")
    if os.path.isabs(selected_workdir):
        raise ProfileError("workdir must be relative")
    selected_workdir = os.path.normpath(selected_workdir)
    if selected_workdir == ".." or selected_workdir.startswith("../"):
        raise ProfileError("workdir must stay inside the repository")
    if selected_workdir in ("", "."):
        selected_workdir = "."
    return {
        "cmd": _effective_cmd(selected_cmd, selected_setup, selected_workdir),
        "image": selected_image,
        "where": selected_where,
        "host": host if host is not None else selected.get("host"),
        "timeout": timeout_s if timeout_s is not None else selected.get("timeout_s", default_timeout),
        "caches": selected_caches,
        "artifacts": artifacts if artifacts is not None else selected.get("artifacts", []),
        "needs": selected_needs,
        "cpus": cpus if cpus is not None else selected.get("cpus"),
        "memory_mb": memory_mb if memory_mb is not None else selected.get("memory_mb"),
        "adapter": adapter,
        "source": source,
        "schema": selected.get("schema", 1),
        "setup": selected_setup,
        "workdir": selected_workdir,
        "test_summary": selected.get("test_summary"),
    }
