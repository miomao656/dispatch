"""Worker agent: heartbeats, leases, docker execution, self-cleanup.

Cleanup contract (best practice for build runners):

- a finished job's workspace is removed immediately after the attempt is
  reported (`execute`'s finally), so source trees never pile up on busy
  workers; the persistent caches live under `cache_root` and are untouched;
- orphaned workspaces from a crash are swept after `workspace_ttl` (default
  30 min) even while other jobs run, excluding the active jobs;
- managed containers carry `dispatch.managed=1` / `dispatch.job=<id>` labels
  and `--init`; containers whose job is no longer running (crash/cancel) are
  killed/removed by `sweep_containers`, and a timed-out/killed command also
  force-removes the container;
- caches are pruned LRU to `cache_max_mb` only while idle (a running job may
  hold a cache mount), and dangling (untagged) images are pruned at most once
  per `image_prune_interval` (tagged pre-pull images are never removed).
"""
import inspect
import json
import os
import re
import signal
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime

from . import __version__
from .artifacts import MAX_ARTIFACT_BYTES, collect_artifacts
from .runner import shell_command
from .profile import clean_env, clean_install, clean_services, install_image_tag


class _JobCancelled(Exception):
    """Internal signal that a cancelled job must not start its container."""


def sweep_workspaces(root, ttl_s, now=None, keep=()):
    """Delete finished job workspaces older than ttl_s. Returns removed paths.

    `keep` names (job ids / directory names) are active workspaces and are never
    removed, so a sweep is safe while other jobs run.
    """
    now = time.time() if now is None else now
    keep = set(str(name) for name in keep)
    removed = []
    try:
        names = os.listdir(root)
    except OSError:
        return removed
    for name in names:
        if name in keep:
            continue
        path = os.path.join(root, name)
        try:
            if os.path.isdir(path) and now - os.path.getmtime(path) > ttl_s:
                shutil.rmtree(path, ignore_errors=True)
                removed.append(path)
        except OSError:
            pass
    return removed


def remove_workspace(root, workspace):
    """Remove one finished job workspace, confined to root. Returns True if a
    directory was removed. Symlinks and paths outside root are refused."""
    root_real = os.path.realpath(root)
    path_real = os.path.realpath(workspace)
    if not path_real.startswith(root_real + os.sep):
        return False
    if not os.path.isdir(path_real):
        return False
    shutil.rmtree(path_real, ignore_errors=True)
    return True


def _dir_size(path):
    total = 0
    for dirpath, _, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


def prune_caches(root, max_mb):
    """Drop least-recently-used cache dirs until the total fits max_mb."""
    entries = []
    total = 0
    try:
        names = os.listdir(root)
    except OSError:
        return []
    for name in names:
        path = os.path.join(root, name)
        if os.path.isdir(path):
            size = _dir_size(path)
            entries.append((os.path.getmtime(path), size, path))
            total += size
    entries.sort()
    removed = []
    while total > max_mb * 1024 * 1024 and entries:
        _, size, path = entries.pop(0)
        shutil.rmtree(path, ignore_errors=True)
        total -= size
        removed.append(path)
    return removed


def safe_rel_path(path):
    """Only simple relative paths are allowed as cache mount targets."""
    if not path:
        raise ValueError("empty cache path")
    rel = path.strip("/")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("unsafe cache path %r" % path)
    return rel


def native_cmd(lease, cache_root):
    """Prepare a native (non-Docker) workspace and return its shell argv.

    Cache paths become symlinks into the persistent cache so local macOS runs
    keep the same cache semantics as container mounts without requiring Docker.
    """
    workspace = lease["workspace"]
    os.makedirs(workspace, exist_ok=True)
    for cache in lease.get("caches") or []:
        rel = safe_rel_path(cache.get("path", ""))
        key = safe_rel_path(cache.get("key", ""))
        src = os.path.join(cache_root, key)
        os.makedirs(src, exist_ok=True)
        dst = os.path.join(workspace, rel)
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.islink(dst) or os.path.isfile(dst):
            os.unlink(dst)
        elif os.path.isdir(dst):
            shutil.rmtree(dst)
        os.symlink(src, dst)
    return ["sh", "-c", shell_command(lease["cmd"])]


def _kill_process_group(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _native_runner(cmd, cwd, on_line, timeout=None, on_proc=None, env=None,
                   cancel_event=None):
    kwargs = {}
    if env:
        process_env = os.environ.copy()
        process_env.update(env)
        kwargs["env"] = process_env
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1,
                            start_new_session=True, **kwargs)
    def check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            _kill_process_group(proc)
            return True
        return False

    if on_proc is not None and on_proc(proc):
        return 125
    if check_cancel():
        return 125
    timed_out = {"flag": False}

    def expire():
        timed_out["flag"] = True
        _kill_process_group(proc)

    timer = threading.Timer(float(timeout), expire) if timeout else None
    if timer:
        timer.start()
    try:
        try:
            for line in proc.stdout:
                if check_cancel():
                    return 125
                on_line(line)
            if check_cancel():
                return 125
            code = proc.wait()
            if check_cancel():
                return 125
        except BaseException:
            _kill_process_group(proc)
            raise
        return 124 if timed_out["flag"] else code
    finally:
        if timer:
            timer.cancel()


def ensure_owner(path, uid):
    """When the agent runs as root (container/docker-outside-of-docker), hand the
    directory to the job uid so a --cap-drop ALL container can still write it."""
    if uid != 0 and os.geteuid() == 0:  # pragma: no cover - only exercised as root
        try:
            os.chown(path, uid, uid)
        except OSError:
            pass


def resource_shares(lease, services=None):
    """Return the CPU share and per-container memory shares for a job.

    The job's CPU and memory values are a total budget when sidecars are
    present. Memory remainder goes to the main container; every service gets
    the same base share.
    """
    if services is None:
        services = lease.get("services") or []
    services = clean_services(services)
    count = 1 + len(services)
    cpus = lease.get("cpus")
    cpu_share = float(cpus) / count if services and cpus is not None else cpus
    memory = lease.get("memory_mb")
    if services and memory is not None:
        memory = int(memory)
        share, remainder = divmod(memory, count)
        if share < 1:
            raise ValueError("memory_mb must provide at least 1 MiB per container")
        memories = [share + remainder] + [share for _ in services]
    else:
        memories = [memory for _ in range(count)]
    return cpu_share, memories


def docker_cmd(lease, uid, cache_root, network=None):
    """Build the docker invocation for a lease; creates cache/workspace dirs.

    Container best practices: `--rm`, `--init` (PID 1 reaps zombies), no
    capabilities, non-root uid, no-new-privileges, pid ceiling, HOME in the
    disposable writable layer, and ownership labels for orphan cleanup.
    """
    workspace = lease["workspace"]
    job = str(lease["job"])
    image = lease.get("image")
    if not isinstance(image, str) or not image or image.startswith("-"):
        raise ValueError("invalid image")
    env = clean_env(lease["env"] if "env" in lease else {})
    if network is not None and (
            not isinstance(network, str) or not network or network.startswith("-")):
        raise ValueError("invalid network")
    services = clean_services(lease.get("services") or [])
    cpu_share, memories = resource_shares(lease, services)
    os.makedirs(workspace, exist_ok=True)
    ensure_owner(workspace, uid)
    cmd = ["docker", "run", "--rm", "--init", "--name", "dispatch-" + job,
           "--label", "dispatch.managed=1", "--label", "dispatch.job=" + job,
           "--cap-drop", "ALL", "--user", "%d:%d" % (uid, uid),
           "--security-opt", "no-new-privileges", "--pids-limit", "2048",
           "-e", "HOME=/tmp"]
    for key in sorted(env):
        cmd += ["-e", key]
    if network is not None:
        cmd += ["--network", network]
    if cpu_share:
        cmd += ["--cpus", str(cpu_share)]
    if lease.get("memory_mb"):
        memory = "%dM" % memories[0]
        cmd += ["--memory", memory, "--memory-swap", memory]
    for cache in lease.get("caches") or []:
        rel = safe_rel_path(cache.get("path", ""))
        key = safe_rel_path(cache.get("key", ""))
        src = os.path.join(cache_root, key)
        os.makedirs(src, exist_ok=True)
        ensure_owner(src, uid)
        dst = os.path.join(workspace, rel)
        os.makedirs(dst, exist_ok=True)
        ensure_owner(dst, uid)
        cmd += ["-v", "%s:/w/%s" % (src, rel)]
    cmd += ["-v", "%s:/w" % workspace, "-w", "/w", image, "sh", "-c",
            shell_command(lease["cmd"])]
    return cmd


def install_dockerfile(image, install, env=None):
    """Render the Dockerfile that bakes root install commands into a derived image."""
    if (not isinstance(image, str) or not image or image.startswith("-")
            or any(char.isspace() for char in image)):
        raise ValueError("invalid image")
    commands = clean_install(install)
    environment = clean_env(env or {})
    lines = ["FROM " + image, "USER root"]
    for key in sorted(environment):
        lines.append("ARG " + key)
    script = "set -e; " + "\n".join(commands)
    lines.append("RUN " + json.dumps(["sh", "-c", script]))
    return "\n".join(lines) + "\n"


def install_build_cmd(tag, dockerfile, context, env=None):
    """Build the legacy-compatible `docker build` command with env-backed build args."""
    environment = clean_env(env or {})
    cmd = ["docker", "build", "--label", "dispatch.deps=1", "--tag", tag,
           "--file", dockerfile]
    for key in sorted(environment):
        cmd += ["--build-arg", key]
    cmd.append(context)
    return cmd


_IMAGE_SIZE_RE = re.compile(r"^\s*([0-9.]+)\s*([kKMGTP]?B)\s*$")
_SIZE_MB = {"B": 1.0 / (1024 * 1024), "kB": 1000.0 / (1024 * 1024), "KB": 1000.0 / (1024 * 1024),
            "MB": 1.0, "GB": 1024.0, "TB": 1024.0 * 1024, "PB": 1024.0 * 1024 * 1024}


def parse_image_size_mb(text):
    """Approximate Docker's human image size string as MiB."""
    match = _IMAGE_SIZE_RE.match(text or "")
    if not match:
        return 0
    try:
        value = float(match.group(1))
    except ValueError:
        return 0
    return int(round(value * _SIZE_MB.get(match.group(2), 0.0)))


def parse_image_created(text):
    """Parse Docker's `CreatedAt` format (e.g. '2026-12-31 18:46:05 +0000 UTC')."""
    value = (text or "").strip()
    if value.endswith(" UTC"):
        value = value[:-4]
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(value, fmt).timestamp())
        except ValueError:
            continue
    return 0


def parse_docker_images(stdout):
    """Parse `docker images --format '{{.Repository}}:{{.Tag}}|{{.ID}}|{{.Size}}|{{.CreatedAt}}'`."""
    images = []
    for line in (stdout or "").splitlines():
        parts = [part.strip() for part in line.strip().split("|")]
        if len(parts) != 4 or not parts[0] or not parts[1]:
            continue
        name, image_id, size, created = parts
        if name == "<none>:<none>" or name.startswith("<none>"):
            continue
        images.append({
            "name": name,
            "id": image_id,
            "size_mb": parse_image_size_mb(size),
            "created": parse_image_created(created),
            "derived": name.startswith("dispatch-deps:"),
        })
    return images


def select_derived_prune(entries, ttl_s, max_count, now):
    """Return derived image names to remove: TTL-expired, then oldest over max_count."""
    derived = [entry for entry in entries or []
               if isinstance(entry, dict) and entry.get("derived") and entry.get("name")]
    def stamp(entry):
        return entry.get("last_used") or entry.get("created") or 0

    derived.sort(key=lambda entry: (stamp(entry), entry.get("name") or ""))
    expired = []
    kept = []
    for entry in derived:
        used = stamp(entry)
        if ttl_s and ttl_s > 0 and used and used < now - ttl_s:
            expired.append(entry)
        else:
            kept.append(entry)
    overflow = []
    while max_count is not None and max_count >= 0 and len(kept) > max_count:
        overflow.append(kept.pop(0))
    return [entry["name"] for entry in expired + overflow]


def service_cmd(lease, service, network):
    """Build the detached Docker command for one sidecar service."""
    service = clean_services([service])[0]
    if not isinstance(network, str) or not network or network.startswith("-"):
        raise ValueError("invalid network")
    job = str(lease["job"])
    name = service["name"]
    services = clean_services(lease.get("services") or [service])
    if not any(item["name"] == name for item in services):
        services.append(service)
    service_index = next(index for index, item in enumerate(services)
                         if item["name"] == name)
    cpu_share, memories = resource_shares(lease, services)
    cmd = ["docker", "run", "-d", "--name", "dispatch-%s-%s" % (job, name),
           "--network", network, "--network-alias", name,
           "--label", "dispatch.managed=1", "--label", "dispatch.job=" + job,
           "--init", "--security-opt", "no-new-privileges", "--pids-limit", "2048"]
    if cpu_share:
        cmd += ["--cpus", str(cpu_share)]
    if lease.get("memory_mb"):
        memory = "%dM" % memories[service_index + 1]
        cmd += ["--memory", memory, "--memory-swap", memory]
    for key in sorted(service["env"]):
        cmd += ["-e", key]
    cmd.append(service["image"])
    return cmd


def docker_kill(name):
    """Best-effort stop and remove of a job container. `docker rm -f` is the
    fallback for a stuck/unresponsive `docker kill` (and for containers whose
    docker client already vanished). Returns whether removal succeeded."""
    try:
        subprocess.run(["docker", "kill", name], capture_output=True, text=True, timeout=30)
        out = subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True,
                             timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    output = ((getattr(out, "stdout", "") or "") + (getattr(out, "stderr", "") or "")).lower()
    return (getattr(out, "returncode", 1) == 0 or "no such container" in output
            or "no such object" in output)


def docker_ps_managed():
    """Names of containers labelled `dispatch.managed=1` (running or stopped)."""
    try:
        out = subprocess.run(
            ["docker", "ps", "-a", "--filter", "label=dispatch.managed=1",
             "--format", "{{.Names}}"],
            capture_output=True, text=True)
    except OSError:
        return []
    if out.returncode != 0:
        return []
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def _run_command(cmd, timeout=None, env=None):
    kwargs = {}
    if env:
        process_env = os.environ.copy()
        process_env.update(env)
        kwargs["env"] = process_env
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kwargs)


def docker_network_ls():
    """List networks carrying dispatch's management label."""
    try:
        out = subprocess.run(
            ["docker", "network", "ls", "--filter", "label=dispatch.managed=1",
             "--format", "{{.Name}}"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def docker_network_rm(name):
    """Best-effort removal of one managed Docker network."""
    try:
        out = subprocess.run(["docker", "network", "rm", name],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    output = ((getattr(out, "stdout", "") or "") +
              (getattr(out, "stderr", "") or "")).lower()
    return (getattr(out, "returncode", 1) == 0 or "no such network" in output
            or "no such object" in output)


def sweep_networks(running, lister=None, remove=None):
    """Remove managed per-job networks except those for active jobs."""
    lister = docker_network_ls if lister is None else lister
    remove = docker_network_rm if remove is None else remove
    active = {"dispatch-%s-net" % job for job in running}
    stale = [name for name in lister() if name not in active]
    for name in stale:
        remove(name)
    return stale


def sweep_containers(running, ps=None, remove=None, keep=()):
    """Kill+remove managed containers whose job is not in `running`.

    Orphans appear when the agent process died mid-job or a cancel raced the
    heartbeat; active jobs are shielded by name (`dispatch-<job>`).
    """
    ps = docker_ps_managed if ps is None else ps
    remove = docker_kill if remove is None else remove
    active = set("dispatch-" + str(job) for job in running)
    active.update(str(name) for name in keep)
    stale = [name for name in ps() if name not in active]
    for name in stale:
        remove(name)
    return stale


def prune_dangling_images():
    """Remove untagged/dangling Docker images (never tagged pre-pull images).
    Returns True when the prune ran successfully."""
    try:
        out = subprocess.run(["docker", "image", "prune", "-f"],
                             capture_output=True, text=True)
    except OSError:
        return False
    return out.returncode == 0


def _container_name(cmd):
    if "--name" in cmd:
        return cmd[cmd.index("--name") + 1]
    return None


def _docker_runner(cmd, on_line, timeout=None, env=None, cancel_event=None):
    kwargs = {}
    if env:
        process_env = os.environ.copy()
        process_env.update(env)
        kwargs["env"] = process_env
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, **kwargs)
    timeout = None if timeout is None else max(0.0, float(timeout))
    timed_out = {"flag": False}

    def stop():
        name = _container_name(cmd)
        if name:
            docker_kill(name)
        killer = getattr(proc, "kill", None)
        poll = getattr(proc, "poll", None)
        if killer is not None and (poll is None or poll() is None):
            try:
                killer()
            except OSError:
                pass

    def expire():
        timed_out["flag"] = True
        stop()

    def check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            stop()
            return True
        return False

    if check_cancel():
        return 125

    timer = threading.Timer(timeout, expire) if timeout is not None else None
    if timer:
        timer.start()
    try:
        try:
            for line in proc.stdout:
                if check_cancel():
                    return 125
                on_line(line)
            if check_cancel():
                return 125
            code = proc.wait()
            if check_cancel():
                return 125
        except BaseException:
            stop()
            raise
        return 125 if check_cancel() else (124 if timed_out["flag"] else code)
    finally:
        if timer:
            timer.cancel()


_DEFAULT_DOCKER_RUNNER = _docker_runner
_DEFAULT_NATIVE_RUNNER = _native_runner


def _supports_keyword(function, name):
    if function in (_DEFAULT_DOCKER_RUNNER, _DEFAULT_NATIVE_RUNNER):
        return True
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(name)
    if parameter is not None and parameter.kind != inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values())


class Agent:
    def __init__(self, name, server, token, slots=1, labels=None, uid=1000,
                 cache_root="/var/lib/dispatch/cache", workspace_root="/var/lib/dispatch/ws",
                 heartbeat=5.0, cache_max_mb=4096, workspace_ttl=1800,
                 runner=None, killer=None, ps=None, image_pruner=None,
                 image_prune_interval=3600, sleep=time.sleep, backend="docker",
                 command_runner=None, network_lister=None, network_remover=None,
                 service_ready_timeout=60, clock=time.time, service_health_interval=5.0,
                 service_health_failures=2, service_health_wait=None,
                 deps_ttl_s=14 * 86400, deps_max=4, inventory_interval=30.0,
                 deps_pruner=None):
        if backend not in ("docker", "native"):
            raise ValueError("backend must be docker or native")
        self.name = name
        self.server = server.rstrip("/")
        self.token = token
        self.slots = int(slots)
        self.labels = list(labels or ["linux"])
        self.uid = int(uid)
        self.cache_root = cache_root
        self.workspace_root = workspace_root
        self.heartbeat_s = float(heartbeat)
        self.cache_max_mb = int(cache_max_mb)
        self.workspace_ttl = int(workspace_ttl)
        self.backend = backend
        self._procs = {}
        self.runner = runner or _docker_runner
        self.killer = killer or docker_kill
        self.ps = ps or docker_ps_managed
        self.image_pruner = image_pruner or prune_dangling_images
        self.image_prune_interval = float(image_prune_interval)
        self._last_image_prune = None
        self.sleep = sleep
        self.clock = clock
        self.command_runner = command_runner or _run_command
        self.network_lister = network_lister or docker_network_ls
        self.network_remover = network_remover or docker_network_rm
        self.service_ready_timeout = float(service_ready_timeout)
        self.service_poll_interval = 0.2
        self.service_health_interval = float(service_health_interval)
        if self.service_health_interval < 0:
            raise ValueError("service_health_interval must be non-negative")
        self.service_health_failures = int(service_health_failures)
        if self.service_health_failures < 1:
            raise ValueError("service_health_failures must be at least 1")
        self.service_health_wait = service_health_wait
        self.deps_ttl_s = float(deps_ttl_s)
        self.deps_max = int(deps_max)
        self.inventory_interval = float(inventory_interval)
        self.deps_pruner = deps_pruner
        self._inventory = None
        self._inventory_at = None
        self._usage_path = os.path.join(cache_root, ".dispatch-deps-used.json")
        self._image_usage = None
        self.running = set()
        self._generations = {}
        self._lock = threading.RLock()
        self.stopped = threading.Event()
        self._cancel_events = {}
        self._service_containers = {}
        self._networks = {}
        self._pending_cleanup = set()
        self._pending_release = set()
        self._exited = set()

    # -- HTTP ----------------------------------------------------------
    def post(self, path, body, timeout=40):
        headers = {"Content-Type": "application/json", "X-Dispatch-Host-Token": self.token}
        if isinstance(body, dict) and body.get("generation") is not None:
            headers["X-Dispatch-Generation"] = str(body["generation"])
        request = urllib.request.Request(
            self.server + path, data=json.dumps(body).encode(),
            headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")

    def post_bytes(self, path, data, timeout=120):
        headers = {"Content-Type": "application/gzip", "X-Dispatch-Host-Token": self.token}
        generation = urllib.parse.parse_qs(
            urllib.parse.urlsplit(path).query).get("generation", [None])[0]
        if generation is not None:
            headers["X-Dispatch-Generation"] = generation
        request = urllib.request.Request(
            self.server + path, data=data,
            headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")

    def _post_retry(self, path, body, timeout=40, attempts=3):
        last = None
        for attempt in range(attempts):
            try:
                return self.post(path, body, timeout=timeout)
            except Exception as exc:
                last = exc
                if attempt + 1 < attempts:
                    self.sleep(0.5 * (2 ** attempt))
        raise last

    def _post_bytes_retry(self, path, data, timeout=120, attempts=2):
        last = None
        for attempt in range(attempts):
            try:
                return self.post_bytes(path, data, timeout=timeout)
            except Exception as exc:
                last = exc
                if attempt + 1 < attempts:
                    self.sleep(0.5 * (2 ** attempt))
        raise last

    def _send_log(self, job_id, chunk, generation=None):
        if chunk:
            body = {"chunk": chunk}
            if generation is not None:
                body["generation"] = generation
            try:
                self._post_retry("/v1/attempts/%s/log" % job_id, body)
            except Exception:
                pass

    def _report_service_states(self, job_id, states, generation=None):
        """Best-effort sidecar observability; reporting never fails a job."""
        if not states:
            return
        body = {"services": [dict(state) for state in states]}
        if generation is not None:
            body["generation"] = generation
        try:
            self.post("/v1/attempts/%s/services" % job_id, body)
        except Exception:
            pass

    def _command(self, cmd, timeout=30, env=None):
        if env:
            return self.command_runner(cmd, timeout=timeout, env=env)
        return self.command_runner(cmd, timeout=timeout)

    def _check_runner_env(self):
        if not _supports_keyword(self.runner, "env"):
            raise ValueError("configured runner does not support env")

    def _check_runner_cancellation(self):
        if (self.runner is not _DEFAULT_DOCKER_RUNNER
                and not _supports_keyword(self.runner, "cancel_event")):
            raise ValueError("configured runner does not support cancellation")

    def _track_service(self, job_id, name):
        with self._lock:
            self._service_containers.setdefault(job_id, set()).add(name)

    def _track_network(self, job_id, network):
        with self._lock:
            self._networks.setdefault(job_id, set()).add(network)

    def _cleanup_services(self, job_id):
        with self._lock:
            containers = set(self._service_containers.get(job_id, ()))
            networks = set(self._networks.get(job_id, ()))
        succeeded_containers = set()
        for name in sorted(containers):
            try:
                result = self.killer(name)
            except Exception:
                continue
            if result is not False:
                succeeded_containers.add(name)
        succeeded_networks = set()
        for network in sorted(networks):
            try:
                result = self.network_remover(network)
            except Exception:
                continue
            if result is not False:
                succeeded_networks.add(network)
        with self._lock:
            remaining_containers = (
                self._service_containers.get(job_id, set()) - succeeded_containers)
            remaining_networks = self._networks.get(job_id, set()) - succeeded_networks
            if remaining_containers:
                self._service_containers[job_id] = remaining_containers
            else:
                self._service_containers.pop(job_id, None)
            if remaining_networks:
                self._networks[job_id] = remaining_networks
            else:
                self._networks.pop(job_id, None)
            cleaned = not remaining_containers and not remaining_networks
            if not cleaned:
                self._pending_cleanup.add(job_id)
        return cleaned

    def _release_job(self, job_id):
        with self._lock:
            if job_id not in self._exited:
                return False
            self.running.discard(job_id)
            self._generations.pop(job_id, None)
            self._pending_cleanup.discard(job_id)
            self._pending_release.discard(job_id)
            self._exited.discard(job_id)
            self._cancel_events.pop(job_id, None)
            self._procs.pop(job_id, None)
            self._service_containers.pop(job_id, None)
            self._networks.pop(job_id, None)
        return True

    def _finish_cleanup(self, job_id):
        with self._lock:
            self._exited.add(job_id)
        if self._cleanup_services(job_id):
            return self._release_job(job_id)
        with self._lock:
            self._pending_release.add(job_id)
        return False

    def _retry_cleanup(self, job_id):
        cleaned = self._cleanup_services(job_id)
        if cleaned:
            with self._lock:
                self._pending_cleanup.discard(job_id)
                should_release = (job_id in self._pending_release
                                  and job_id in self._exited)
            if should_release:
                self._release_job(job_id)
        return cleaned

    @staticmethod
    def _cancelled(event):
        return event is not None and event.is_set()

    def _wait_ready(self, job_id, service, container, event, execute_deadline=None):
        name = service["name"]
        deadline = self.clock() + max(0.0, self.service_ready_timeout)
        if execute_deadline is not None:
            deadline = min(deadline, execute_deadline)
        interval = max(0.0, self.service_poll_interval)
        max_attempts = (max(1, int(self.service_ready_timeout / interval) + 1)
                        if interval else 1)
        attempts = 0
        while True:
            if self._cancelled(event):
                raise _JobCancelled("job cancelled during service %s readiness" % name)
            if execute_deadline is not None and self.clock() >= execute_deadline:
                raise TimeoutError("job execution deadline exceeded")
            remaining = deadline - self.clock()
            probe = self._service_probe(service, container)
            try:
                result = self._command(
                    probe, timeout=max(0.1, min(5.0, remaining if remaining > 0 else 0.1)))
            except Exception:
                if execute_deadline is not None and self.clock() >= execute_deadline:
                    raise TimeoutError("job execution deadline exceeded") from None
                raise RuntimeError("service %s readiness probe failed" % name) from None
            attempts += 1
            returncode = getattr(result, "returncode", 0)
            if execute_deadline is not None and self.clock() >= execute_deadline:
                raise TimeoutError("job execution deadline exceeded")
            if returncode == 0:
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled during service %s readiness" % name)
                return
            if self._cancelled(event):
                raise _JobCancelled("job cancelled during service %s readiness" % name)
            if self.clock() >= deadline or attempts >= max_attempts:
                raise RuntimeError(
                    "service %s readiness probe failed with exit code %s"
                    % (name, returncode))
            self.sleep(min(interval, max(0.0, deadline - self.clock())))

    def _check_execute_deadline(self, deadline):
        if deadline is not None and self.clock() >= deadline:
            raise TimeoutError("job execution deadline exceeded")

    def _setup_command(self, cmd, deadline, env=None, limit=30):
        self._check_execute_deadline(deadline)
        timeout = limit if deadline is None else max(0.1, min(limit, deadline - self.clock()))
        try:
            result = self._command(cmd, timeout=timeout, env=env)
        except Exception:
            self._check_execute_deadline(deadline)
            raise
        self._check_execute_deadline(deadline)
        return result

    def _ensure_install_image(self, lease, install, on_line, event, deadline):
        """Return a cached worker image with the plan's root install commands baked in."""
        image = lease.get("image")
        if (not isinstance(image, str) or not image or image.startswith("-")
                or any(char.isspace() for char in image)):
            raise ValueError("invalid image")
        inspected = self._setup_command(
            ["docker", "image", "inspect", "--format={{.Id}}", image], deadline)
        base_id = (getattr(inspected, "stdout", "") or "").strip()
        if getattr(inspected, "returncode", 0) != 0 or not base_id:
            detail = (getattr(inspected, "stderr", "")
                      or getattr(inspected, "stdout", "") or "").strip() or "image not found"
            raise RuntimeError(
                "could not inspect base image %s: %s" % (image, detail[:500]))
        env = clean_env(lease["env"] if "env" in lease else {})
        tag = install_image_tag(base_id, install, env)
        cached = self._setup_command(
            ["docker", "image", "inspect", "--format={{.Id}}", tag], deadline)
        if getattr(cached, "returncode", 0) == 0 and (getattr(cached, "stdout", "") or "").strip():
            self._mark_image_used(tag)
            return tag
        runner_kwargs = {}
        if env:
            self._check_runner_env()
            runner_kwargs["env"] = env
        self._check_runner_cancellation()
        if _supports_keyword(self.runner, "cancel_event"):
            runner_kwargs["cancel_event"] = event
        if self._cancelled(event):
            raise _JobCancelled("job cancelled before dependency install")
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise TimeoutError("job execution deadline exceeded")
        context = tempfile.mkdtemp(prefix="dispatch-deps-")
        try:
            dockerfile = os.path.join(context, "Dockerfile")
            with open(dockerfile, "w", encoding="utf-8") as handle:
                handle.write(install_dockerfile(image, install, env))
            build_cmd = install_build_cmd(tag, dockerfile, context, env)
            on_line("agent: installing dependencies into %s\n" % tag)
            code = self.runner(build_cmd, on_line, remaining, **runner_kwargs)
            if code == 124:
                raise TimeoutError("job execution deadline exceeded")
            if code != 0:
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled during dependency install")
                raise RuntimeError("dependency install failed with exit %s" % code)
        finally:
            shutil.rmtree(context, ignore_errors=True)
        self._mark_image_used(tag)
        return tag

    def _service_probe(self, service, container):
        if isinstance(service["ready"], list):
            return ["docker", "exec", container] + list(service["ready"])
        return ["docker", "exec", container, "sh", "-c", service["ready"]]

    def _start_services(self, lease, services, network, event, execute_deadline=None,
                        service_states=None):
        job_id = lease["job"]
        states = service_states if service_states is not None else [
            {"name": service["name"], "state": "starting"} for service in services]
        generation = int(lease.get("generation") or 1)
        self._report_service_states(job_id, states, generation=generation)
        try:
            self._track_network(job_id, network)
            result = self._setup_command([
                "docker", "network", "create", "--label", "dispatch.managed=1",
                "--label", "dispatch.job=" + str(job_id), network], execute_deadline)
            if getattr(result, "returncode", 0) != 0:
                detail = (getattr(result, "stderr", "") or
                          getattr(result, "stdout", "") or "").strip()
                raise RuntimeError("could not create Docker network %s: %s" % (network, detail))
            for index, service in enumerate(services):
                name = service["name"]
                container = "dispatch-%s-%s" % (job_id, name)
                self._track_service(job_id, container)
                result = self._setup_command(service_cmd(lease, service, network),
                                             execute_deadline, env=service["env"])
                if getattr(result, "returncode", 0) != 0:
                    detail = (getattr(result, "stderr", "") or
                              getattr(result, "stdout", "") or "").strip()
                    raise RuntimeError("service %s failed to start: %s" % (name, detail))
                self._wait_ready(job_id, service, container, event, execute_deadline)
                states[index] = {"name": name, "state": "ready"}
                self._report_service_states(job_id, states, generation=generation)
        except Exception as exc:
            for state in states:
                if state["state"] != "ready":
                    state.update({"state": "failed", "detail": "service setup failed"})
            self._report_service_states(job_id, states, generation=generation)
            raise
        return states

    def _preflight_cleanup(self, job_id):
        """Remove stale labelled Docker identities before a retry starts."""
        job_id = str(job_id)
        errors = []
        containers = []
        networks = []
        try:
            result = self._command([
                "docker", "ps", "-a", "--filter", "label=dispatch.managed=1",
                "--filter", "label=dispatch.job=" + job_id,
                "--format", "{{.Names}}"], timeout=30)
            if getattr(result, "returncode", 0) != 0:
                detail = (getattr(result, "stderr", "") or
                          getattr(result, "stdout", "") or "container listing failed").strip()
                errors.append(detail)
            else:
                containers = [line.strip() for line in
                              (getattr(result, "stdout", "") or "").splitlines()
                              if line.strip()]
        except Exception as exc:
            errors.append("container listing failed: %s" % exc)
        try:
            result = self._command([
                "docker", "network", "ls", "--filter", "label=dispatch.managed=1",
                "--filter", "label=dispatch.job=" + job_id,
                "--format", "{{.Name}}"], timeout=30)
            if getattr(result, "returncode", 0) != 0:
                detail = (getattr(result, "stderr", "") or
                          getattr(result, "stdout", "") or "network listing failed").strip()
                errors.append(detail)
            else:
                networks = [line.strip() for line in
                            (getattr(result, "stdout", "") or "").splitlines()
                            if line.strip()]
        except Exception as exc:
            errors.append("network listing failed: %s" % exc)
        for name in containers:
            try:
                removed = self.killer(name)
            except Exception as exc:
                errors.append("could not remove container %s: %s" % (name, exc))
            else:
                if removed is False:
                    errors.append("could not remove container %s" % name)
        for name in networks:
            try:
                removed = self.network_remover(name)
            except Exception as exc:
                errors.append("could not remove network %s: %s" % (name, exc))
            else:
                if removed is False:
                    errors.append("could not remove network %s" % name)
        if errors:
            raise RuntimeError("preflight cleanup failed for job %s: %s"
                               % (job_id, "; ".join(errors)))

    def _service_health_monitor(self, job_id, services, states, stop_event, on_line,
                                service_failure, wait=None, generation=None):
        failures = {service["name"]: 0 for service in services}
        wait = wait or self.service_health_wait or stop_event.wait
        while not stop_event.is_set():
            try:
                stopped = wait(self.service_health_interval)
            except Exception:
                return
            if stopped or stop_event.is_set():
                return
            for index, service in enumerate(services):
                if stop_event.is_set():
                    return
                name = service["name"]
                container = "dispatch-%s-%s" % (job_id, name)
                try:
                    result = self._command(self._service_probe(service, container), timeout=5)
                    returncode = getattr(result, "returncode", 0)
                    detail = "exit %s" % returncode
                except Exception:
                    returncode = 1
                    detail = "probe failed"
                if returncode == 0:
                    failures[name] = 0
                    continue
                failures[name] += 1
                if failures[name] < self.service_health_failures:
                    continue
                service_failure[name] = detail
                state = {"name": name, "state": "unhealthy",
                         "detail": "health probe failed"}
                if index < len(states):
                    states[index] = state
                else:
                    states.append(state)
                self._report_service_states(job_id, states, generation=generation)
                on_line("agent error: service %s became unhealthy during job\n" % name)
                with self._lock:
                    cancel_event = self._cancel_events.get(job_id)
                    if cancel_event is not None:
                        cancel_event.set()
                try:
                    self.killer("dispatch-" + str(job_id))
                except Exception as exc:
                    on_line("agent error: could not kill main container after service %s "
                            "failure: %s\n" % (name, exc))
                return

    def _start_service_health_monitor(self, job_id, services, states, on_line,
                                      service_failure, generation=None):
        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._service_health_monitor,
            args=(job_id, services, states, stop_event, on_line, service_failure),
            kwargs={"wait": self.service_health_wait, "generation": generation}, daemon=True,
            name="dispatch-service-health-" + str(job_id))
        thread.start()
        return thread, stop_event

    @staticmethod
    def _stop_service_health(thread, stop_event):
        if thread is not None:
            stop_event.set()
            thread.join()

    def _mark_services_stopped(self, job_id, states, generation=None):
        for state in states:
            if state.get("state") not in ("unhealthy", "failed"):
                state["state"] = "stopped"
        self._report_service_states(job_id, states, generation=generation)

    # -- lease lifecycle -------------------------------------------------
    def heartbeat_once(self):
        with self._lock:
            running = sorted(self.running)
        now = self.clock()
        if (self._inventory is None or self._inventory_at is None
                or now - self._inventory_at >= self.inventory_interval):
            try:
                self._inventory = self._collect_inventory()
            except Exception:
                self._inventory = {"agent_version": __version__,
                                   "features": self._features(), "images": []}
            self._inventory_at = now
        reply = self.post("/v1/hosts/%s/heartbeat" % self.name,
                          {"running": running, "slots": self.slots,
                           "labels": self.labels,
                           "workspace_root": self.workspace_root,
                           "backend": self.backend, "protocol": 2,
                           "inventory": self._inventory})
        for job_id in reply.get("cancel") or []:
            self.kill(job_id)
        lease = reply.get("lease")
        if lease:
            try:
                self.start(lease)
            except RuntimeError as exc:
                self._send_log(lease["job"], "agent error: %s\n" % exc,
                               generation=int(lease.get("generation") or 1))
                raise
        return lease

    def _features(self):
        if self.backend == "docker":
            return ["docker", "install", "services"]
        return ["native"]

    def _collect_inventory(self):
        inventory = {"agent_version": __version__, "features": self._features()}
        root = self.workspace_root if os.path.isdir(self.workspace_root) else (
            self.cache_root if os.path.isdir(self.cache_root) else ".")
        try:
            inventory["disk_free_mb"] = int(shutil.disk_usage(root).free // (1024 * 1024))
        except OSError:
            inventory["disk_free_mb"] = None
        try:
            inventory["cache_used_mb"] = (int(_dir_size(self.cache_root) // (1024 * 1024))
                                          if os.path.isdir(self.cache_root) else 0)
        except OSError:
            inventory["cache_used_mb"] = 0
        images = []
        if self.backend == "docker":
            try:
                result = self._command([
                    "docker", "images", "--no-trunc",
                    "--format",
                    "{{.Repository}}:{{.Tag}}|{{.ID}}|{{.Size}}|{{.CreatedAt}}"], timeout=10)
            except Exception:
                result = None
            if result is not None and getattr(result, "returncode", 1) == 0:
                images = parse_docker_images(getattr(result, "stdout", "") or "")
                usage = self._usage()
                for image in images:
                    if image["derived"]:
                        image["last_used"] = int(usage.get(image["name"], 0))
        inventory["images"] = images
        return inventory

    def _usage(self):
        if self._image_usage is None:
            try:
                with open(self._usage_path, encoding="utf-8") as handle:
                    value = json.load(handle)
            except (OSError, ValueError):
                value = {}
            if not isinstance(value, dict):
                value = {}
            self._image_usage = {
                str(name): number for name, number in value.items()
                if isinstance(name, str) and isinstance(number, (int, float))
                and not isinstance(number, bool)}
        return self._image_usage

    def _mark_image_used(self, name):
        usage = self._usage()
        usage[name] = self.clock()
        try:
            os.makedirs(self.cache_root, exist_ok=True)
            temporary = self._usage_path + ".tmp"
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(usage, handle, sort_keys=True)
            os.replace(temporary, self._usage_path)
        except OSError:
            pass
        if self._inventory and isinstance(self._inventory.get("images"), list):
            for image in self._inventory["images"]:
                if isinstance(image, dict) and image.get("name") == name:
                    image["last_used"] = usage[name]

    def prune_derived_images(self, now):
        """Remove TTL/LRU-expired derived dependency images when the worker is idle."""
        if self._inventory is None:
            try:
                self._inventory = self._collect_inventory()
                self._inventory_at = self.clock()
            except Exception:
                return []
        names = select_derived_prune(
            self._inventory.get("images") or [], self.deps_ttl_s, self.deps_max, now)
        removed = []
        for name in names:
            try:
                result = self._command(["docker", "rmi", name], timeout=60)
            except Exception:
                continue
            if getattr(result, "returncode", 1) == 0:
                removed.append(name)
        if removed:
            self._inventory = None
            self._inventory_at = None
        return removed

    def kill(self, job_id):
        """Kill a cancelled container and release its slot."""
        with self._lock:
            event = self._cancel_events.get(job_id)
            if event is None:
                event = threading.Event()
                self._cancel_events[job_id] = event
            event.set()
        if self.backend == "native":
            proc = self._procs.get(job_id)
            if proc is not None:
                _kill_process_group(proc)
            return
        self._track_service(job_id, "dispatch-" + str(job_id))
        self._cleanup_services(job_id)

    def start(self, lease):
        job_id = lease["job"]
        generation = int(lease.get("generation") or 1)
        with self._lock:
            if job_id in self.running:
                active_generation = self._generations.get(job_id, 1)
                if active_generation != generation:
                    raise RuntimeError(
                        "job %s is still active for generation %s; refusing generation %s"
                        % (job_id, active_generation, generation))
                return
            if len(self.running) >= self.slots:
                return
            self.running.add(job_id)
            self._generations[job_id] = generation
            self._cancel_events[job_id] = threading.Event()
        thread = threading.Thread(target=self._run_and_forget, args=(lease,), daemon=True)
        thread.start()

    def _run_and_forget(self, lease):
        try:
            self.execute(lease)
        finally:
            self._finish_cleanup(lease["job"])

    def execute(self, lease):
        if self.backend == "native":
            return self._execute_native(lease)
        started = self.clock()
        job_id = lease["job"]
        generation = int(lease.get("generation") or 1)
        timeout_s = lease.get("timeout_s")
        timeout_display = 600 if timeout_s is None else timeout_s
        deadline = started + (float(timeout_s) if timeout_s is not None else 600.0)
        with self._lock:
            event = self._cancel_events.get(job_id)
            if event is None:
                event = threading.Event()
                self._cancel_events[job_id] = event
        root = self.workspace_root.rstrip("/")
        if not (lease.get("workspace") or "").startswith(root + "/"):
            lease = dict(lease, workspace=os.path.join(root, job_id))
        workspace = lease["workspace"]
        buffer = []
        buffer_lock = threading.Lock()

        def on_line(line):
            chunk = None
            with buffer_lock:
                buffer.append(line)
                if len(buffer) >= 20:
                    chunk = "".join(buffer)
                    del buffer[:]
            if chunk is not None:
                self._send_log(job_id, chunk, generation=generation)

        def flush_buffer():
            with buffer_lock:
                if not buffer:
                    return
                chunk = "".join(buffer)
                del buffer[:]
            self._send_log(job_id, chunk, generation=generation)

        cmd = None
        network = None
        services = []
        env = {}
        service_states = []
        services_started = False
        service_failure = {}
        health_thread = None
        health_stop = None
        stopped_reported = False
        try:
            try:
                env = clean_env(lease["env"] if "env" in lease else {})
                services = clean_services(lease["services"] if "services" in lease else [])
                install = clean_install(lease["install"] if "install" in lease else [])
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled before container start")
                if int(lease.get("generation") or 1) > 1:
                    self._preflight_cleanup(job_id)
                if install:
                    image = self._ensure_install_image(
                        lease, install, on_line, event, deadline)
                    lease = dict(lease, image=image)
                if services:
                    network = "dispatch-%s-net" % job_id
                    service_states = [
                        {"name": service["name"], "state": "starting"}
                        for service in services]
                    services_started = True
                    self._start_services(lease, services, network, event, deadline,
                                         service_states=service_states)
                if network is None:
                    cmd = docker_cmd(lease, self.uid, self.cache_root)
                else:
                    cmd = docker_cmd(lease, self.uid, self.cache_root, network=network)
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled before container start")
                runner_timeout = deadline - self.clock()
                if runner_timeout <= 0:
                    raise TimeoutError("job execution deadline exceeded")
                runner_kwargs = {}
                if env:
                    self._check_runner_env()
                    runner_kwargs["env"] = env
                self._check_runner_cancellation()
                if _supports_keyword(self.runner, "cancel_event"):
                    runner_kwargs["cancel_event"] = event
                self._track_service(job_id, "dispatch-" + str(job_id))
                if services:
                    health_thread, health_stop = self._start_service_health_monitor(
                        job_id, services, service_states, on_line, service_failure,
                        generation=generation)
                try:
                    exit_code = self.runner(cmd, on_line, runner_timeout, **runner_kwargs)
                    if self.clock() >= deadline:
                        raise TimeoutError("job execution deadline exceeded")
                except TimeoutError:
                    on_line("agent: job timed out after %ss\n" % timeout_display)
                    exit_code = 124
                except Exception as exc:  # pragma: no cover - defensive
                    if self.clock() >= deadline:
                        on_line("agent: job timed out after %ss\n" % timeout_display)
                        exit_code = 124
                    else:
                        on_line("agent error: %s\n" % exc)
                        exit_code = 125
                finally:
                    self._stop_service_health(health_thread, health_stop)
            except TimeoutError:
                on_line("agent: job timed out after %ss\n" % timeout_display)
                exit_code = 124
            except Exception as exc:
                on_line("agent error: %s\n" % exc)
                exit_code = 125
            if service_failure:
                exit_code = 125
            self._cleanup_services(job_id)
            if services_started and not stopped_reported:
                self._mark_services_stopped(job_id, service_states, generation=generation)
                stopped_reported = True
            flush_buffer()
            if lease.get("artifact_patterns"):
                try:
                    bundle = collect_artifacts(workspace, lease["artifact_patterns"],
                                               MAX_ARTIFACT_BYTES)
                    if bundle:
                        path = "/v1/attempts/%s/artifact" % job_id
                        path += "?generation=%s" % generation
                        self._post_bytes_retry(path, bundle)
                except Exception as exc:
                    on_line("agent: artifact upload failed: %s\n" % exc)
            flush_buffer()
            # Remove the workspace before reporting finish, so a client that
            # observes the terminal state never races a lingering directory.
            remove_workspace(self.workspace_root, workspace)
            finish = {"exit": exit_code, "duration": round(self.clock() - started, 2)}
            finish["generation"] = generation
            self._post_retry("/v1/attempts/%s/finish" % job_id, finish)
            return exit_code
        finally:
            self._stop_service_health(health_thread, health_stop)
            cleaned = self._cleanup_services(job_id)
            if services_started and not stopped_reported:
                self._mark_services_stopped(job_id, service_states, generation=generation)
            with self._lock:
                if cleaned and self._cancel_events.get(job_id) is event:
                    self._cancel_events.pop(job_id, None)
            # Fallback for a failed log/finish post (the normal path already
            # removed it above). The workspace is disposable: source is
            # re-synced per job and caches live under cache_root.
            remove_workspace(self.workspace_root, workspace)

    def _execute_native(self, lease):
        started = time.time()
        job_id = lease["job"]
        generation = int(lease.get("generation") or 1)
        with self._lock:
            event = self._cancel_events.get(job_id)
            if event is None:
                event = threading.Event()
                self._cancel_events[job_id] = event
        root = self.workspace_root.rstrip("/")
        if not (lease.get("workspace") or "").startswith(root + "/"):
            lease = dict(lease, workspace=os.path.join(root, job_id))
        workspace = lease["workspace"]
        try:
            buffer = []
            buffer_lock = threading.Lock()

            def on_line(line):
                chunk = None
                with buffer_lock:
                    buffer.append(line)
                    if len(buffer) >= 20:
                        chunk = "".join(buffer)
                        del buffer[:]
                if chunk is not None:
                    self._send_log(job_id, chunk, generation=generation)

            def flush_buffer():
                with buffer_lock:
                    if not buffer:
                        return
                    chunk = "".join(buffer)
                    del buffer[:]
                self._send_log(job_id, chunk, generation=generation)

            def on_proc(proc):
                with self._lock:
                    self._procs[job_id] = proc
                    cancelled = self._cancelled(event)
                    if cancelled:
                        _kill_process_group(proc)
                    return cancelled

            try:
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled before native start")
                env = clean_env(lease["env"] if "env" in lease else {})
                services = clean_services(lease["services"] if "services" in lease else [])
                install = clean_install(lease["install"] if "install" in lease else [])
                if services:
                    raise ValueError("services require the docker backend")
                if install:
                    raise ValueError("install requires the docker backend")
                cmd = native_cmd(lease, self.cache_root)
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled before native start")
                runner_kwargs = {}
                if env:
                    runner_kwargs["env"] = env
                if _supports_keyword(_native_runner, "cancel_event"):
                    runner_kwargs["cancel_event"] = event
                exit_code = _native_runner(cmd, workspace, on_line,
                                           lease.get("timeout_s"), on_proc, **runner_kwargs)
            except Exception as exc:  # pragma: no cover - defensive
                on_line("agent error: %s\n" % exc)
                exit_code = 125
            flush_buffer()
            if lease.get("artifact_patterns"):
                try:
                    bundle = collect_artifacts(workspace, lease["artifact_patterns"],
                                               MAX_ARTIFACT_BYTES)
                    if bundle:
                        path = "/v1/attempts/%s/artifact" % job_id
                        path += "?generation=%s" % generation
                        self._post_bytes_retry(path, bundle)
                except Exception as exc:
                    on_line("agent: artifact upload failed: %s\n" % exc)
            flush_buffer()
            remove_workspace(self.workspace_root, workspace)
            finish = {"exit": exit_code, "duration": round(time.time() - started, 2)}
            finish["generation"] = generation
            self._post_retry("/v1/attempts/%s/finish" % job_id, finish)
            return exit_code
        finally:
            with self._lock:
                if self._cancel_events.get(job_id) is event:
                    self._cancel_events.pop(job_id, None)
            self._procs.pop(job_id, None)
            remove_workspace(self.workspace_root, workspace)

    # -- housekeeping ---------------------------------------------------
    def housekeep(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            for job_id in list(self._pending_cleanup):
                self._retry_cleanup(job_id)
        with self._lock:
            running = set(self.running)
            keep = {name for job_id, names in self._service_containers.items()
                    if job_id in running for name in names}
        swept = sweep_workspaces(self.workspace_root, self.workspace_ttl,
                                 now=now, keep=running)
        if self.backend == "native":
            pruned = [] if running else prune_caches(self.cache_root, self.cache_max_mb)
            return {"swept": swept, "pruned": pruned, "containers": [],
                    "images": False, "deps_pruned": []}
        containers = sweep_containers(running, ps=self.ps, remove=self.killer, keep=keep)
        networks = sweep_networks(running, lister=self.network_lister,
                                  remove=self.network_remover)
        pruned = []
        images = False
        deps_pruned = []
        if not running:
            pruned = prune_caches(self.cache_root, self.cache_max_mb)
            if (self._last_image_prune is None
                    or now - self._last_image_prune >= self.image_prune_interval):
                images = bool(self.image_pruner())
                if self.deps_pruner is not None:
                    deps_pruned = self.deps_pruner(now) or []
                self._last_image_prune = now
        return {"swept": swept, "pruned": pruned, "containers": containers,
                "images": images, "networks": networks, "deps_pruned": deps_pruned}

    def run_forever(self, max_heartbeats=None):
        count = 0
        while not self.stopped.is_set():
            try:
                self.heartbeat_once()
            except Exception:  # pragma: no cover - defensive
                pass
            self.housekeep()
            count += 1
            if max_heartbeats is not None and count >= max_heartbeats:
                return count
            self.sleep(self.heartbeat_s)
        return count

    def stop(self):
        self.stopped.set()


def cli_main(argv=None):  # pragma: no cover - entry point
    import argparse
    parser = argparse.ArgumentParser(prog="dispatch-agent")
    parser.add_argument("--name", required=True)
    parser.add_argument("--server", default="http://127.0.0.1:8129")
    parser.add_argument("--token", default=os.environ.get("DISPATCH_HOST_TOKEN", ""))
    parser.add_argument("--slots", type=int, default=1)
    parser.add_argument("--labels", default="linux")
    parser.add_argument("--uid", type=int, default=1000)
    parser.add_argument("--cache-root", default="/var/lib/dispatch/cache")
    parser.add_argument("--workspace-root", default="/var/lib/dispatch/ws")
    parser.add_argument("--heartbeat", type=float, default=5.0)
    parser.add_argument("--cache-max-mb", type=int, default=4096)
    parser.add_argument("--workspace-ttl", type=int, default=1800)
    parser.add_argument("--backend", choices=("docker", "native"), default="docker")
    parser.add_argument("--service-health-interval", type=float, default=5.0)
    parser.add_argument("--deps-ttl-days", type=float, default=14.0)
    parser.add_argument("--deps-max", type=int, default=4)
    parser.add_argument("--once", type=int, default=None)
    args = parser.parse_args(argv)
    agent = Agent(name=args.name, server=args.server, token=args.token, slots=args.slots,
                  labels=args.labels.split(","), uid=args.uid, cache_root=args.cache_root,
                  workspace_root=args.workspace_root, heartbeat=args.heartbeat,
                  cache_max_mb=args.cache_max_mb, workspace_ttl=args.workspace_ttl,
                  backend=args.backend, service_health_interval=args.service_health_interval,
                  deps_ttl_s=args.deps_ttl_days * 86400, deps_max=args.deps_max)
    agent.deps_pruner = agent.prune_derived_images
    agent.run_forever(args.once)
    return 0


if __name__ == "__main__":  # pragma: no cover
    cli_main()
