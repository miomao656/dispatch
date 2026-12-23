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
import signal
import shutil
import subprocess
import threading
import time
import urllib.request

from .artifacts import MAX_ARTIFACT_BYTES, collect_artifacts
from .runner import shell_command
from .profile import clean_env, clean_services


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
    if lease.get("cpus"):
        cmd += ["--cpus", str(lease["cpus"])]
    if lease.get("memory_mb"):
        memory = "%dM" % int(lease["memory_mb"])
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


def service_cmd(lease, service, network):
    """Build the detached Docker command for one sidecar service."""
    service = clean_services([service])[0]
    if not isinstance(network, str) or not network or network.startswith("-"):
        raise ValueError("invalid network")
    job = str(lease["job"])
    name = service["name"]
    cmd = ["docker", "run", "-d", "--name", "dispatch-%s-%s" % (job, name),
           "--network", network, "--network-alias", name,
           "--label", "dispatch.managed=1", "--label", "dispatch.job=" + job,
           "--init", "--security-opt", "no-new-privileges", "--pids-limit", "2048"]
    if lease.get("cpus"):
        cmd += ["--cpus", str(lease["cpus"])]
    if lease.get("memory_mb"):
        memory = "%dM" % int(lease["memory_mb"])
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
                 service_ready_timeout=60, clock=time.time):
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
        self.running = set()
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
        request = urllib.request.Request(
            self.server + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Dispatch-Host-Token": self.token})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")

    def post_bytes(self, path, data, timeout=120):
        request = urllib.request.Request(
            self.server + path, data=data,
            headers={"Content-Type": "application/gzip",
                     "X-Dispatch-Host-Token": self.token})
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

    def _send_log(self, job_id, chunk):
        if chunk:
            try:
                self._post_retry("/v1/attempts/%s/log" % job_id, {"chunk": chunk})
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
        last = ""
        while True:
            if self._cancelled(event):
                raise _JobCancelled("job cancelled during service %s readiness" % name)
            if execute_deadline is not None and self.clock() >= execute_deadline:
                raise TimeoutError("job execution deadline exceeded")
            remaining = deadline - self.clock()
            if isinstance(service["ready"], list):
                probe = ["docker", "exec", container] + list(service["ready"])
            else:
                probe = ["docker", "exec", container, "sh", "-c", service["ready"]]
            try:
                result = self._command(
                    probe, timeout=max(0.1, min(5.0, remaining if remaining > 0 else 0.1)))
            except Exception as exc:
                if execute_deadline is not None and self.clock() >= execute_deadline:
                    raise TimeoutError("job execution deadline exceeded") from None
                detail = "%s; last probe output: %s" % (exc, last or "<none>")
                raise RuntimeError("service %s readiness probe failed: %s" % (name, detail)) from None
            attempts += 1
            returncode = getattr(result, "returncode", 0)
            output = "\n".join(part for part in (
                getattr(result, "stdout", "") or "",
                getattr(result, "stderr", "") or "") if part)
            last = output.strip()[-500:] or "exit %s" % returncode
            if execute_deadline is not None and self.clock() >= execute_deadline:
                raise TimeoutError("job execution deadline exceeded")
            if returncode == 0:
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled during service %s readiness" % name)
                return
            if self._cancelled(event):
                raise _JobCancelled("job cancelled during service %s readiness" % name)
            if self.clock() >= deadline or attempts >= max_attempts:
                raise RuntimeError("service %s readiness failed: %s" % (name, last))
            self.sleep(min(interval, max(0.0, deadline - self.clock())))

    def _check_execute_deadline(self, deadline):
        if deadline is not None and self.clock() >= deadline:
            raise TimeoutError("job execution deadline exceeded")

    def _setup_command(self, cmd, deadline, env=None):
        self._check_execute_deadline(deadline)
        timeout = 30 if deadline is None else max(0.1, min(30, deadline - self.clock()))
        try:
            result = self._command(cmd, timeout=timeout, env=env)
        except Exception:
            self._check_execute_deadline(deadline)
            raise
        self._check_execute_deadline(deadline)
        return result

    def _start_services(self, lease, services, network, event, execute_deadline=None):
        job_id = lease["job"]
        self._track_network(job_id, network)
        result = self._setup_command([
            "docker", "network", "create", "--label", "dispatch.managed=1",
            "--label", "dispatch.job=" + str(job_id), network], execute_deadline)
        if getattr(result, "returncode", 0) != 0:
            detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
            raise RuntimeError("could not create Docker network %s: %s" % (network, detail))
        for service in services:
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

    # -- lease lifecycle -------------------------------------------------
    def heartbeat_once(self):
        with self._lock:
            running = sorted(self.running)
        reply = self.post("/v1/hosts/%s/heartbeat" % self.name,
                          {"running": running, "slots": self.slots,
                           "labels": self.labels,
                           "workspace_root": self.workspace_root})
        for job_id in reply.get("cancel") or []:
            self.kill(job_id)
        lease = reply.get("lease")
        if lease:
            self.start(lease)
        return lease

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
        with self._lock:
            if lease["job"] in self.running or len(self.running) >= self.slots:
                return
            self.running.add(lease["job"])
            self._cancel_events[lease["job"]] = threading.Event()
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

        def on_line(line):
            buffer.append(line)
            if len(buffer) >= 20:
                self._send_log(job_id, "".join(buffer))
                del buffer[:]

        cmd = None
        network = None
        services = []
        env = {}
        try:
            try:
                env = clean_env(lease["env"] if "env" in lease else {})
                services = clean_services(lease["services"] if "services" in lease else [])
                if self._cancelled(event):
                    raise _JobCancelled("job cancelled before container start")
                if services:
                    network = "dispatch-%s-net" % job_id
                    self._start_services(lease, services, network, event, deadline)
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
            except TimeoutError:
                on_line("agent: job timed out after %ss\n" % timeout_display)
                exit_code = 124
            except Exception as exc:
                on_line("agent error: %s\n" % exc)
                exit_code = 125
            self._cleanup_services(job_id)
            if buffer:
                self._send_log(job_id, "".join(buffer))
                del buffer[:]
            if lease.get("artifact_patterns"):
                try:
                    bundle = collect_artifacts(workspace, lease["artifact_patterns"],
                                               MAX_ARTIFACT_BYTES)
                    if bundle:
                        self._post_bytes_retry("/v1/attempts/%s/artifact" % job_id, bundle)
                except Exception as exc:
                    on_line("agent: artifact upload failed: %s\n" % exc)
            if buffer:
                self._send_log(job_id, "".join(buffer))
            # Remove the workspace before reporting finish, so a client that
            # observes the terminal state never races a lingering directory.
            remove_workspace(self.workspace_root, workspace)
            self._post_retry("/v1/attempts/%s/finish" % job_id,
                             {"exit": exit_code,
                              "duration": round(self.clock() - started, 2)})
            return exit_code
        finally:
            cleaned = self._cleanup_services(job_id)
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

            def on_line(line):
                buffer.append(line)
                if len(buffer) >= 20:
                    self._send_log(job_id, "".join(buffer))
                    del buffer[:]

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
                if services:
                    raise ValueError("services require the docker backend")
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
            if buffer:
                self._send_log(job_id, "".join(buffer))
                del buffer[:]
            if lease.get("artifact_patterns"):
                try:
                    bundle = collect_artifacts(workspace, lease["artifact_patterns"],
                                               MAX_ARTIFACT_BYTES)
                    if bundle:
                        self._post_bytes_retry("/v1/attempts/%s/artifact" % job_id, bundle)
                except Exception as exc:
                    on_line("agent: artifact upload failed: %s\n" % exc)
            if buffer:
                self._send_log(job_id, "".join(buffer))
            remove_workspace(self.workspace_root, workspace)
            self._post_retry("/v1/attempts/%s/finish" % job_id,
                             {"exit": exit_code,
                              "duration": round(time.time() - started, 2)})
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
                    "images": False}
        containers = sweep_containers(running, ps=self.ps, remove=self.killer, keep=keep)
        networks = sweep_networks(running, lister=self.network_lister,
                                  remove=self.network_remover)
        pruned = []
        images = False
        if not running:
            pruned = prune_caches(self.cache_root, self.cache_max_mb)
            if (self._last_image_prune is None
                    or now - self._last_image_prune >= self.image_prune_interval):
                images = bool(self.image_pruner())
                self._last_image_prune = now
        return {"swept": swept, "pruned": pruned, "containers": containers,
                "images": images, "networks": networks}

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
    parser.add_argument("--once", type=int, default=None)
    args = parser.parse_args(argv)
    Agent(name=args.name, server=args.server, token=args.token, slots=args.slots,
          labels=args.labels.split(","), uid=args.uid, cache_root=args.cache_root,
          workspace_root=args.workspace_root, heartbeat=args.heartbeat,
          cache_max_mb=args.cache_max_mb, workspace_ttl=args.workspace_ttl,
          backend=args.backend
          ).run_forever(args.once)
    return 0


if __name__ == "__main__":  # pragma: no cover
    cli_main()
