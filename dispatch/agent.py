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


def _native_runner(cmd, cwd, on_line, timeout=None, on_proc=None):
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1,
                            start_new_session=True)
    if on_proc is not None:
        on_proc(proc)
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
                on_line(line)
            code = proc.wait()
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


def docker_cmd(lease, uid, cache_root):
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
    os.makedirs(workspace, exist_ok=True)
    ensure_owner(workspace, uid)
    cmd = ["docker", "run", "--rm", "--init", "--name", "dispatch-" + job,
           "--label", "dispatch.managed=1", "--label", "dispatch.job=" + job,
           "--cap-drop", "ALL", "--user", "%d:%d" % (uid, uid),
           "--security-opt", "no-new-privileges", "--pids-limit", "2048",
           "-e", "HOME=/tmp"]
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


def docker_kill(name):
    """Best-effort stop and remove of a job container. `docker rm -f` is the
    fallback for a stuck/unresponsive `docker kill` (and for containers whose
    docker client already vanished)."""
    subprocess.run(["docker", "kill", name], capture_output=True)
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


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


def sweep_containers(running, ps=None, remove=None):
    """Kill+remove managed containers whose job is not in `running`.

    Orphans appear when the agent process died mid-job or a cancel raced the
    heartbeat; active jobs are shielded by name (`dispatch-<job>`).
    """
    ps = docker_ps_managed if ps is None else ps
    remove = docker_kill if remove is None else remove
    active = set("dispatch-" + str(job) for job in running)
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


def _docker_runner(cmd, on_line, timeout=None):
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    timeout = float(timeout) if timeout and float(timeout) > 0 else None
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

    timer = threading.Timer(float(timeout), expire) if timeout else None
    if timer:
        timer.start()
    try:
        try:
            for line in proc.stdout:
                on_line(line)
            code = proc.wait()
        except BaseException:
            stop()
            raise
        return 124 if timed_out["flag"] else code
    finally:
        if timer:
            timer.cancel()


class Agent:
    def __init__(self, name, server, token, slots=1, labels=None, uid=1000,
                 cache_root="/var/lib/dispatch/cache", workspace_root="/var/lib/dispatch/ws",
                 heartbeat=5.0, cache_max_mb=4096, workspace_ttl=1800,
                 runner=None, killer=None, ps=None, image_pruner=None,
                 image_prune_interval=3600, sleep=time.sleep, backend="docker"):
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
        self.running = set()
        self._lock = threading.Lock()
        self.stopped = threading.Event()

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
        if self.backend == "native":
            proc = self._procs.get(job_id)
            if proc is not None:
                _kill_process_group(proc)
            with self._lock:
                self.running.discard(job_id)
            return
        self.killer("dispatch-" + str(job_id))
        with self._lock:
            self.running.discard(job_id)

    def start(self, lease):
        with self._lock:
            if lease["job"] in self.running or len(self.running) >= self.slots:
                return
            self.running.add(lease["job"])
        thread = threading.Thread(target=self._run_and_forget, args=(lease,), daemon=True)
        thread.start()

    def _run_and_forget(self, lease):
        try:
            self.execute(lease)
        finally:
            with self._lock:
                self.running.discard(lease["job"])

    def execute(self, lease):
        if self.backend == "native":
            return self._execute_native(lease)
        started = time.time()
        job_id = lease["job"]
        root = self.workspace_root.rstrip("/")
        if not (lease.get("workspace") or "").startswith(root + "/"):
            lease = dict(lease, workspace=os.path.join(root, job_id))
        workspace = lease["workspace"]
        try:
            cmd = docker_cmd(lease, self.uid, self.cache_root)
            buffer = []

            def on_line(line):
                buffer.append(line)
                if len(buffer) >= 20:
                    self._send_log(job_id, "".join(buffer))
                    del buffer[:]

            try:
                exit_code = self.runner(cmd, on_line, lease.get("timeout_s"))
            except TimeoutError:
                on_line("agent: job timed out after %ss\n" % lease.get("timeout_s"))
                name = _container_name(cmd)
                if name:
                    self.killer(name)
                exit_code = 124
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
            # Remove the workspace before reporting finish, so a client that
            # observes the terminal state never races a lingering directory.
            remove_workspace(self.workspace_root, workspace)
            self._post_retry("/v1/attempts/%s/finish" % job_id,
                             {"exit": exit_code,
                              "duration": round(time.time() - started, 2)})
            return exit_code
        finally:
            # Fallback for a failed log/finish post (the normal path already
            # removed it above). The workspace is disposable: source is
            # re-synced per job and caches live under cache_root.
            remove_workspace(self.workspace_root, workspace)

    def _execute_native(self, lease):
        started = time.time()
        job_id = lease["job"]
        root = self.workspace_root.rstrip("/")
        if not (lease.get("workspace") or "").startswith(root + "/"):
            lease = dict(lease, workspace=os.path.join(root, job_id))
        workspace = lease["workspace"]
        try:
            cmd = native_cmd(lease, self.cache_root)
            buffer = []

            def on_line(line):
                buffer.append(line)
                if len(buffer) >= 20:
                    self._send_log(job_id, "".join(buffer))
                    del buffer[:]

            def on_proc(proc):
                with self._lock:
                    self._procs[job_id] = proc

            try:
                exit_code = _native_runner(cmd, workspace, on_line,
                                           lease.get("timeout_s"), on_proc)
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
            self._procs.pop(job_id, None)
            remove_workspace(self.workspace_root, workspace)

    # -- housekeeping ---------------------------------------------------
    def housekeep(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            running = set(self.running)
        swept = sweep_workspaces(self.workspace_root, self.workspace_ttl,
                                 now=now, keep=running)
        if self.backend == "native":
            pruned = [] if running else prune_caches(self.cache_root, self.cache_max_mb)
            return {"swept": swept, "pruned": pruned, "containers": [],
                    "images": False}
        containers = sweep_containers(running, ps=self.ps, remove=self.killer)
        pruned = []
        images = False
        if not running:
            pruned = prune_caches(self.cache_root, self.cache_max_mb)
            if (self._last_image_prune is None
                    or now - self._last_image_prune >= self.image_prune_interval):
                images = bool(self.image_pruner())
                self._last_image_prune = now
        return {"swept": swept, "pruned": pruned, "containers": containers,
                "images": images}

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
