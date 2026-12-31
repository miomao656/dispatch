"""Per-repo dispatch build plans: `.dispatch/build.json`, `.dispatch.toml`,
built-in adapters, and image auto-detection.

The TOML profile is a deliberately small flat subset parsed with the standard
library (no runtime dependencies on Python 3.9+).  The JSON plan supports the
same fields with schema=2.  Unknown keys and malformed values are rejected.
"""
import copy
import hashlib
import json
import os
import re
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
        "cache": [".gradle-user=gradle-user"],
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

SDKMANAGER = "/opt/android-sdk-linux/cmdline-tools/latest/bin/sdkmanager"
ANDROID_SDK_ROOT = "/opt/android-sdk-linux"

_PROFILE_KEYS = {"schema", "adapter", "image", "cmd", "cache", "setup", "install",
                 "android_sdk", "apt", "workdir",
                 "where", "timeout_s", "cpus", "memory_mb", "artifacts", "needs",
                 "host", "test_summary", "env", "services"}

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SERVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SERVICE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
_SERVICE_KEYS = {"name", "image", "env", "ready"}
_ANDROID_PACKAGE_RE = re.compile(
    r"^(?:platforms;android-[0-9]+(?:\.[0-9]+)?|build-tools;[0-9]+(?:\.[0-9]+)*"
    r"|platform-tools|cmdline-tools;latest)$")
_APT_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]*$")


class ProfileError(ValueError):
    """Invalid or missing dispatch profile/configuration."""


def clean_env(value):
    """Return a validated environment mapping or raise a clear profile error."""
    if not isinstance(value, dict):
        raise ProfileError("dispatch profile: env must be a JSON object")
    if len(value) > 64:
        raise ProfileError("dispatch profile: env must contain at most 64 entries")
    cleaned = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _ENV_NAME_RE.fullmatch(key):
            raise ProfileError("dispatch profile: invalid env var name %r" % (key,))
        if not isinstance(item, str) or "\x00" in item:
            raise ProfileError("dispatch profile: env %s must be a string without NUL" % key)
        if len(item) > 8192:
            raise ProfileError("dispatch profile: env %s exceeds 8192 characters" % key)
        cleaned[key] = item
    return cleaned


def clean_install(value):
    """Validate root dependency-install commands baked into a cached worker image."""
    if not isinstance(value, list) or len(value) > 32:
        raise ProfileError(
            "dispatch profile: install must be an array of at most 32 commands")
    cleaned = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ProfileError(
                "dispatch profile: install commands must be non-empty strings")
        if "\x00" in item:
            raise ProfileError(
                "dispatch profile: install commands must not contain NUL")
        if len(item) > 8192:
            raise ProfileError(
                "dispatch profile: install command exceeds 8192 characters")
        cleaned.append(item)
    return cleaned


def android_sdk_command(packages):
    """Compile an android_sdk preset into one sdkmanager install command."""
    cleaned = clean_package_list(packages, "android_sdk", _ANDROID_PACKAGE_RE, 16)
    quoted = " ".join(shlex.quote(package) for package in cleaned)
    return "%s --sdk_root=%s --install %s" % (SDKMANAGER, ANDROID_SDK_ROOT, quoted)


def apt_command(packages):
    """Compile an apt preset into one non-interactive install command."""
    cleaned = clean_package_list(packages, "apt", _APT_PACKAGE_RE, 32)
    return ("apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
            "--no-install-recommends " + " ".join(cleaned))


INSTALL_IMAGE_PREFIX = "dispatch-deps:"


def install_image_tag(image_id, install, env=None):
    """Content tag for a base image id, root install commands, and their environment."""
    payload = json.dumps({"image": image_id, "install": list(install),
                          "env": clean_env(env or {})},
                         sort_keys=True, separators=(",", ":"))
    return INSTALL_IMAGE_PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def clean_package_list(value, key, pattern, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise ProfileError(
            "dispatch profile: %s must be an array of at most %d packages"
            % (key, limit))
    cleaned = []
    for item in value:
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise ProfileError(
                "dispatch profile: invalid %s package %r" % (key, item))
        cleaned.append(item)
    return cleaned


def clean_android_sdk(value):
    return clean_package_list(value, "android_sdk", _ANDROID_PACKAGE_RE, 16)


def clean_apt(value):
    return clean_package_list(value, "apt", _APT_PACKAGE_RE, 32)


def clean_services(value):
    """Validate and normalize sidecar service declarations."""
    if not isinstance(value, list):
        raise ProfileError("dispatch profile: services must be a JSON array")
    if len(value) > 8:
        raise ProfileError("dispatch profile: services must contain at most 8 entries")
    cleaned = []
    names = set()
    for index, service in enumerate(value):
        if not isinstance(service, dict):
            raise ProfileError("dispatch profile: services[%d] must be an object" % index)
        unknown = set(service) - _SERVICE_KEYS
        if unknown:
            raise ProfileError(
                "dispatch profile: services[%d] has unknown service key(s): %s"
                % (index, ", ".join(sorted(str(key) for key in unknown))))
        missing = {"name", "image", "ready"} - set(service)
        if missing:
            raise ProfileError(
                "dispatch profile: services[%d] missing required key(s): %s"
                % (index, ", ".join(sorted(missing))))
        name = service["name"]
        if not isinstance(name, str) or not _SERVICE_NAME_RE.fullmatch(name):
            raise ProfileError(
                "dispatch profile: services[%d] name must be a DNS-safe alias" % index)
        if name in names:
            raise ProfileError("dispatch profile: duplicate service name %s" % name)
        image = service["image"]
        if not isinstance(image, str):
            raise ProfileError("dispatch profile: services[%d] image must be a string" % index)
        image = image.strip()
        if not image or not _SERVICE_IMAGE_RE.fullmatch(image):
            raise ProfileError("dispatch profile: services[%d] has an unsafe image" % index)
        try:
            service_env = clean_env(service.get("env", {}))
        except ProfileError as exc:
            raise ProfileError("dispatch profile: services[%d] %s" % (index, exc)) from None
        ready = service["ready"]
        if isinstance(ready, str):
            if not ready.strip():
                raise ProfileError(
                    "dispatch profile: services[%d] ready must not be empty" % index)
            if "\x00" in ready:
                raise ProfileError("dispatch profile: services[%d] ready contains NUL" % index)
            if len(ready) > 4096:
                raise ProfileError("dispatch profile: services[%d] ready exceeds 4096 characters" % index)
        elif isinstance(ready, list):
            if not ready or not all(
                    isinstance(part, str) and part.strip() for part in ready):
                raise ProfileError(
                    "dispatch profile: services[%d] ready must be a non-empty list of "
                    "non-empty strings" % index)
            if any("\x00" in part for part in ready):
                raise ProfileError("dispatch profile: services[%d] ready contains NUL" % index)
            ready = list(ready)
            if len(" ".join(ready)) > 4096:
                raise ProfileError("dispatch profile: services[%d] ready exceeds 4096 characters" % index)
        else:
            raise ProfileError(
                "dispatch profile: services[%d] ready must be a non-empty string or "
                "a non-empty list of non-empty strings" % index)
        cleaned.append({"name": name, "image": image, "env": service_env, "ready": ready})
        names.add(name)
    return cleaned


def redact_plan(plan):
    """Return a deep copy suitable for explain output without env values."""
    redacted = copy.deepcopy(plan)
    if "env" in redacted:
        redacted["env"] = {key: "<redacted>" for key in redacted["env"]}
    if "services" in redacted:
        for service in redacted["services"]:
            if "env" in service:
                service["env"] = {key: "<redacted>" for key in service["env"]}
    return redacted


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
        if value.startswith(("[", "{")):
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
    elif key == "env":
        return clean_env(value)
    elif key == "install":
        return clean_install(value)
    elif key == "android_sdk":
        return clean_android_sdk(value)
    elif key == "apt":
        return clean_apt(value)
    elif key == "services":
        return clean_services(value)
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
        plan[key] = _check(key, value)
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
            default_where="auto", default_timeout=600, default_needs=(), env=None,
            services=None, install=None):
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
    presets = []
    if selected.get("android_sdk"):
        presets.append(android_sdk_command(selected["android_sdk"]))
    if selected.get("apt"):
        presets.append(apt_command(selected["apt"]))
    if install is not None:
        selected_install = clean_install(install)
    else:
        selected_install = selected.get("install", []) + presets
    selected_workdir = selected.get("workdir", ".")
    if os.path.isabs(selected_workdir):
        raise ProfileError("workdir must be relative")
    selected_workdir = os.path.normpath(selected_workdir)
    if selected_workdir == ".." or selected_workdir.startswith("../"):
        raise ProfileError("workdir must stay inside the repository")
    if selected_workdir in ("", "."):
        selected_workdir = "."
    if env is not None:
        selected_env = clean_env(env)
    else:
        merged_env = dict(base.get("env", {}))
        merged_env.update(plan.get("env", {}))
        if adapter == "gradle" and "GRADLE_USER_HOME" not in merged_env:
            # Cache mounts live at <workspace>/.gradle-user. A relative path is
            # resolved from the job cwd after `workdir`, so it works for Docker
            # (/w), native workers (real workspace) and local fallbacks alike.
            depth = len([part for part in selected_workdir.replace("\\", "/").split("/")
                         if part not in ("", ".")])
            merged_env["GRADLE_USER_HOME"] = ("../" * depth) + ".gradle-user"
        selected_env = clean_env(merged_env)
    selected_services = clean_services(
        services if services is not None else selected.get("services", []))
    return {
        "cmd": _effective_cmd(selected_cmd, selected_setup, selected_workdir),
        "image": selected_image,
        "where": selected_where,
        "host": host if host is not None else selected.get("host"),
        "timeout": timeout_s if timeout_s is not None else selected.get("timeout_s", default_timeout),
        "caches": selected_caches,
        "artifacts": artifacts if artifacts is not None else selected.get("artifacts", []),
        "needs": selected_needs,
        "env": selected_env,
        "services": selected_services,
        "cpus": cpus if cpus is not None else selected.get("cpus"),
        "memory_mb": memory_mb if memory_mb is not None else selected.get("memory_mb"),
        "adapter": adapter,
        "source": source,
        "schema": selected.get("schema", 1),
        "setup": selected_setup,
        "install": selected_install,
        "android_sdk": selected.get("android_sdk", []),
        "apt": selected.get("apt", []),
        "workdir": selected_workdir,
        "test_summary": selected.get("test_summary"),
    }
