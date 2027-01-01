"""Job orchestration shared by the CLI and the MCP bridge.

Submits a job, syncs the tree to whichever host is assigned, waits for the result
and returns the final job (including its log).
"""
import hashlib
import base64
import contextlib
import fnmatch
import os
import platform
import shutil
import shlex
import subprocess
import tempfile
import time

from .artifacts import collect_artifacts

try:
    import fcntl
except ImportError:  # pragma: no cover - macOS/Linux have fcntl
    fcntl = None

EXCLUDES = ["node_modules", "target", "build", ".dart_tool", ".gradle", ".venv",
            "__pycache__", "Pods", ".home", ".cargo", ".cache", ".npm", "dist",
            ".gradle-user", "keystore", "*.keystore", "*.jks", "local.properties"]
ROOT_EXCLUDES = ["coverage"]


def _excluded_path(name, root_excludes, user_excludes=()):
    """Whether a relative path is a generated/secret sync exclusion.

    ``ROOT_EXCLUDES`` are output directories only at the repository root, so
    tracked source packages such as ``feature/workshifts/coverage`` survive.
    ``user_excludes`` come from the repo's optional ``.dispatchignore`` file.
    """
    parts = name.split("/")
    if parts and any(fnmatch.fnmatch(parts[0], pattern) for pattern in root_excludes):
        return True
    if any(fnmatch.fnmatch(part, pattern) for part in parts for pattern in EXCLUDES):
        return True
    for pattern in user_excludes:
        anchored = pattern.startswith("/")
        pieces = pattern.lstrip("/").split("/")
        if anchored or len(pieces) > 1:
            if len(pieces) <= len(parts) and all(
                    fnmatch.fnmatch(parts[index], piece)
                    for index, piece in enumerate(pieces)):
                return True
        elif any(fnmatch.fnmatch(part, pieces[0]) for part in parts):
            return True
    return False


def _user_excludes(src):
    """Read one-pattern-per-line exclusions from ``.dispatchignore`` at the repo root."""
    patterns = []
    try:
        with open(os.path.join(src, ".dispatchignore"), encoding="utf-8",
                  errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return patterns
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.rstrip("/")
        if line:
            patterns.append(line)
    return patterns


def _user_git_excludes(patterns):
    """Map ``.dispatchignore`` patterns to git pathspec exclusions."""
    specs = []
    for pattern in patterns:
        if pattern.startswith("/") or "/" in pattern:
            base = ":(exclude,glob)" + pattern.lstrip("/")
        else:
            base = ":(exclude,glob)**/" + pattern
        specs.extend([base, base + "/**"])
    return specs


def _copy_git_entry(source, dest):
    """Hardlink or copy one git metadata entry into a standalone git dir."""
    if os.path.isdir(source) and not os.path.islink(source):
        os.makedirs(dest, exist_ok=True)
        for entry in os.scandir(source):
            _copy_git_entry(entry.path, os.path.join(dest, entry.name))
        return
    if os.path.lexists(dest):
        os.unlink(dest)
    try:
        os.link(source, dest)
    except OSError:
        shutil.copy2(source, dest)


def _materialize_worktree_gitdir(src):
    """Build a standalone temporary git dir for a linked worktree checkout.

    A linked worktree's ``.git`` is only a pointer to the main repository's
    worktree metadata, which does not exist on the worker. Materialize the
    common object/ref store plus the worktree's own HEAD/index so git-aware
    validators work remotely. Returns the temp root containing ``.git``.
    """
    dotgit = os.path.join(src, ".git")
    if not os.path.isfile(dotgit):
        return None
    try:
        with open(dotgit, encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = text.split(":", 1)[1].strip()
    if not os.path.isabs(gitdir):
        gitdir = os.path.join(src, gitdir)
    gitdir = os.path.realpath(gitdir)
    if not os.path.isdir(gitdir):
        return None
    common = gitdir
    try:
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as handle:
            common = os.path.realpath(os.path.join(gitdir, handle.read().strip()))
    except OSError:
        pass
    temp_root = tempfile.mkdtemp(prefix="dispatch-gitdir-")
    target = os.path.join(temp_root, ".git")
    os.makedirs(target)
    for entry in os.scandir(common):
        if entry.name == "worktrees":
            continue
        _copy_git_entry(entry.path, os.path.join(target, entry.name))
    for entry in os.scandir(gitdir):
        if entry.name in ("commondir", "gitdir"):
            continue
        _copy_git_entry(entry.path, os.path.join(target, entry.name))
    return temp_root


def _git(src, *args):
    try:
        return subprocess.run(["git", "-C", src] + list(args), capture_output=True,
                              text=True, timeout=30).stdout
    except Exception:
        return ""


def _root_excludes(src):
    """Root output exclusions that do not shadow tracked source."""
    active = []
    for name in ROOT_EXCLUDES:
        tracked = _git(src, "ls-files", "--", name)
        prefix = name + "/"
        if any(line == name or line.startswith(prefix)
               for line in tracked.splitlines()):
            continue
        active.append(name)
    return active


def _sync_paths(src):
    """Relative member paths for the tar fallback, using the same exclusions."""
    paths = []
    root_excludes = _root_excludes(src)
    user_excludes = _user_excludes(src)

    def walk(rel_dir):
        directory = os.path.join(src, rel_dir) if rel_dir else src
        with os.scandir(directory) as entries:
            for entry in entries:
                rel = entry.name if not rel_dir else rel_dir + "/" + entry.name
                if _excluded_path(rel, root_excludes, user_excludes):
                    continue
                paths.append(rel)
                if entry.is_dir(follow_symlinks=False):
                    walk(rel)

    walk("")
    paths.sort()
    return paths


def tree_id(path):
    """Stable short hash of the working tree that will be synced."""
    root_excludes = _root_excludes(path)
    user_excludes = _user_excludes(path)
    exclude_paths = ([":(exclude)" + name for name in root_excludes]
                     + _user_git_excludes(user_excludes))
    raw = (_git(path, "rev-parse", "HEAD")
           + _git(path, "diff", "HEAD", "--binary", "--", ".", *exclude_paths)
           + _git(path, "status", "--porcelain", "--", ".", *exclude_paths))
    digest = hashlib.sha256(raw.encode())
    untracked = _git(path, "ls-files", "--others", "-z")
    for name in sorted(filter(None, untracked.split("\0"))):
        if _excluded_path(name, root_excludes, user_excludes):
            continue
        digest.update(b"\0" + name.encode())
        try:
            with open(os.path.join(path, name), "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            digest.update(b"<unreadable>")
    return digest.hexdigest()[:16]


def _sync_git_rsync(stage, host, workspace):
    """Push a materialized linked-worktree git dir to host:workspace/.git."""
    target = workspace.rstrip("/") + "/.git"
    subprocess.run(
        ["ssh", host, "rm -rf -- %s && mkdir -p %s"
         % (shlex.quote(target), shlex.quote(target))], check=True)
    done = subprocess.run(
        ["rsync", "-az", "--delete", "--no-owner", "--no-group", "-e", "ssh",
         stage.rstrip("/") + "/.git/", "%s:%s/" % (host, target)],
        capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError("sync failed: " + done.stderr[-400:])


def _sync_git_tar(stage, host, workspace):
    """Stream a materialized linked-worktree git dir as workspace/.git."""
    target = workspace.rstrip("/") + "/.git"
    subprocess.run(["ssh", host, "rm -rf -- " + shlex.quote(target)], check=True)
    env = os.environ.copy()
    env["COPYFILE_DISABLE"] = "1"
    stream = "tar -C %s -cf - .git | ssh %s %s" % (
        shlex.quote(stage), shlex.quote(host),
        shlex.quote("tar --no-same-owner -xf - -C " + workspace))
    done = subprocess.run(stream, shell=True, capture_output=True, text=True, env=env)
    if done.returncode != 0:
        raise RuntimeError("tar sync failed: " + done.stderr[-400:])


def sync_tree(src, host, workspace):
    """Push src to host:workspace; ownership is mapped to the worker's user."""
    subprocess.run(["ssh", host, "mkdir -p " + shlex.quote(workspace)], check=True)
    has_rsync = subprocess.run(["ssh", host, "command -v rsync"],
                               capture_output=True).returncode == 0
    user_excludes = _user_excludes(src)
    root_excludes = _root_excludes(src)
    skip_git = _excluded_path(".git", root_excludes, user_excludes)
    git_stage = None if skip_git else _materialize_worktree_gitdir(src)
    try:
        if has_rsync:
            cmd = ["rsync", "-az", "--delete", "--stats", "--no-owner", "--no-group",
                   "-e", "ssh"]
            for name in EXCLUDES:
                cmd += ["--exclude", name]
            for name in user_excludes:
                anchored = name.startswith("/") or "/" in name
                cmd += ["--exclude", ("/" + name.lstrip("/")) if anchored else name]
            if git_stage:
                cmd += ["--exclude", "/.git"]
            for name in root_excludes:
                cmd += ["--exclude", "/" + name]
            cmd += [src.rstrip("/") + "/", "%s:%s/" % (host, workspace)]
            done = subprocess.run(cmd, capture_output=True, text=True)
            if done.returncode != 0:
                raise RuntimeError("sync failed: " + done.stderr[-400:])
            if git_stage:
                _sync_git_rsync(git_stage, host, workspace)
            for line in done.stdout.splitlines():
                if line.startswith("Total transferred file size:"):
                    return line.split(":", 1)[1].strip()
            return "rsync"
        members = _sync_paths(src)
        if git_stage:
            members = [name for name in members
                       if name != ".git" and not name.startswith(".git/")]
        stream = "tar -C %s -cf - --null --no-recursion -T - | ssh %s %s" % (
            shlex.quote(src.rstrip("/")),
            shlex.quote(host), shlex.quote("tar --no-same-owner -xf - -C " + workspace))
        env = os.environ.copy()
        env["COPYFILE_DISABLE"] = "1"       # macOS tar: do not turn xattrs into ._ AppleDouble files
        done = subprocess.run(stream, shell=True, capture_output=True, text=True, env=env,
                              input="".join(name + "\0" for name in members))
        if done.returncode != 0:
            raise RuntimeError("tar sync failed: " + done.stderr[-400:])
        if git_stage:
            _sync_git_tar(git_stage, host, workspace)
        return "tar stream"
    finally:
        if git_stage:
            shutil.rmtree(git_stage, ignore_errors=True)


def wait_job(http, job_id, timeout, interval=0.5, sleep=time.sleep,
             clock=time.time):
    deadline = clock() + timeout
    job = {}
    while clock() < deadline:
        _, job = http("GET", "/v1/jobs/" + job_id)
        if job.get("state") in ("done", "failed", "cancelled", "pending_sync", "local"):
            return job
        sleep(interval)
    return job


def shell_command(cmd):
    """Render a command array for `sh -c` without losing argument boundaries."""
    if isinstance(cmd, str):
        return cmd
    parts = [str(part) for part in cmd]
    if len(parts) == 1:
        return parts[0]
    return shlex.join(parts)


def _local_shell(cmd, cwd, timeout=None, env=None):
    kwargs = {"cwd": cwd, "timeout": timeout}
    if env:
        process_env = os.environ.copy()
        process_env.update(env)
        kwargs["env"] = process_env
    return subprocess.run(["sh", "-c", shell_command(cmd)], **kwargs)


_NO_LOCAL_LOCK = object()


def _acquire_local_slot(timeout):
    """Acquire one of DISPATCH_LOCAL_SLOTS cross-process local slots (default 1)."""
    if fcntl is None:  # pragma: no cover - Windows
        return _NO_LOCAL_LOCK
    try:
        limit = max(1, int(os.environ.get("DISPATCH_LOCAL_SLOTS", "1")))
    except ValueError:
        limit = 1
    root = os.environ.get("DISPATCH_LOCAL_LOCK_DIR") or tempfile.gettempdir()
    os.makedirs(root, exist_ok=True)
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        for index in range(limit):
            handle = open(os.path.join(root, "dispatch-local-%d.lock" % index), "a+")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except OSError:
                handle.close()
        if time.time() >= deadline:
            return None
        time.sleep(0.2)


def _release_local_slot(handle):
    if handle is None or handle is _NO_LOCAL_LOCK:
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
    except OSError:  # pragma: no cover - defensive
        pass


@contextlib.contextmanager
def sync_job_lock(job_id, timeout=3600.0, poll=0.2):
    """Serialize sync + ready for one job across local clients (sync-agent/CLI)."""
    if fcntl is None:  # pragma: no cover - Windows
        yield
        return
    root = os.environ.get("DISPATCH_SYNC_LOCK_DIR") or tempfile.gettempdir()
    os.makedirs(root, exist_ok=True)
    digest = hashlib.sha256(str(job_id).encode("utf-8")).hexdigest()[:32]
    path = os.path.join(root, "dispatch-sync-%s.lock" % digest)
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        handle = open(path, "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            handle.close()
            if time.time() >= deadline:
                raise TimeoutError("timed out waiting for sync lock for %s" % job_id)
            time.sleep(poll)
    try:
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        except OSError:  # pragma: no cover - defensive
            pass


def _post_local_result(http, job, result):
    body = dict(result)
    body["generation"] = job.get("generation") or 1
    return http("POST", "/v1/jobs/%s/local-result" % job["id"], body)


def _local_artifact_log(http, job_id, repo, artifacts, generation=None):
    if not artifacts:
        return ""
    try:
        bundle = collect_artifacts(repo, artifacts)
        if bundle:
            body = {"data": base64.b64encode(bundle).decode("ascii")}
            if generation is not None:
                body["generation"] = generation
            http("POST", "/v1/jobs/%s/local-artifact" % job_id,
                 body)
    except Exception as exc:
        return "agent: local artifact failed: %s\n" % exc
    return ""


def _client_platform():
    name = platform.system()
    return {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}.get(
        name, name.lower()[:32] or "unknown")


def run_job(http, repo, cmd, image, needs=(), where="auto", caches=(), timeout=600,
            host=None, sync=None, wait=None, local_runner=None, tree=None,
            clock=time.time, sleep=time.sleep, artifacts=(), idempotency_key=None,
            cpus=None, memory_mb=None, blocking=True, wait_seconds=None, env=None,
            services=None, install=None, on_submitted=None):
    """Submit, sync if needed, wait, and return (job, http_status)."""
    spec = {
        "repo": os.path.basename(repo.rstrip("/")),
        "repo_path": os.path.realpath(os.path.expanduser(repo)),
        "cmd": list(cmd),
        "image": image,
        "needs": list(needs),
        "where": where,
        "tree_id": (tree or tree_id)(repo),
        "timeout_s": timeout,
        "caches": list(caches),
        "artifacts": list(artifacts),
        "client_platform": _client_platform(),
    }
    if host:
        spec["host"] = host
    if idempotency_key:
        spec["idempotency_key"] = idempotency_key
    if cpus is not None:
        spec["cpus"] = cpus
    if memory_mb is not None:
        spec["memory_mb"] = memory_mb
    if env:
        spec["env"] = dict(env)
    if services:
        spec["services"] = list(services)
    if install:
        spec["install"] = list(install)
    status, job = http("POST", "/v1/jobs", spec)
    if status == 202 and on_submitted is not None and isinstance(job, dict):
        on_submitted(dict(job))
    if status != 202:
        return job, status
    if job.get("cache_hit") or job.get("state") in ("done", "failed", "cancelled"):
        job["_placement"] = "cache" if job.get("cache_hit") else (
            job.get("host") or job.get("state"))
        return job, status
    if not blocking and job.get("state") not in ("pending_sync", "local"):
        job["_placement"] = job.get("host") or (
            "local" if job.get("state") == "local" else "queue")
        return job, status
    deadline = (clock() + max(0.0, float(wait_seconds)) if blocking and wait_seconds is not None
                else clock() + timeout + 120)
    placement = job.get("host") or ("local" if job.get("state") == "local" else "queue")
    while True:
        state = job.get("state")
        if state in ("done", "failed", "cancelled"):
            job["_placement"] = job.get("host") or placement
            return job, status
        if state == "local":
            placement = "local"
            started = clock()
            if env and local_runner is not None:
                result = {"exit": 125, "duration": round(clock() - started, 2),
                          "logs": "agent error: custom local_runner does not support env\n"}
                _post_local_result(http, job, result)
                final = http("GET", "/v1/jobs/" + job["id"])[1]
                final["_placement"] = "local"
                return final, status
            if services:
                result = {"exit": 125, "duration": round(clock() - started, 2),
                          "logs": "agent error: services require the docker backend\n"}
                _post_local_result(http, job, result)
                final = http("GET", "/v1/jobs/" + job["id"])[1]
                final["_placement"] = "local"
                return final, status
            if install:
                result = {"exit": 125, "duration": round(clock() - started, 2),
                          "logs": "agent error: install requires the docker backend\n"}
                _post_local_result(http, job, result)
                final = http("GET", "/v1/jobs/" + job["id"])[1]
                final["_placement"] = "local"
                return final, status
            slot = None
            try:
                if local_runner is None:
                    slot = _acquire_local_slot(timeout)
                    if slot is None:
                        result = {
                            "exit": 124, "duration": round(clock() - started, 2),
                            "logs": "agent: local fallback busy for %ss\n" % timeout,
                        }
                        _post_local_result(http, job, result)
                        final = http("GET", "/v1/jobs/" + job["id"])[1]
                        final["_placement"] = "local"
                        return final, status
                if local_runner is not None:
                    proc = local_runner(cmd, repo)
                elif env:
                    proc = _local_shell(cmd, repo, timeout=timeout, env=env)
                else:
                    proc = _local_shell(cmd, repo, timeout=timeout)
                result = {"exit": proc.returncode,
                          "duration": round(clock() - started, 2), "logs": ""}
            except subprocess.TimeoutExpired:
                result = {"exit": 124, "duration": round(clock() - started, 2),
                          "logs": "agent: local job timed out after %ss\n" % timeout}
            finally:
                _release_local_slot(slot)
            result["logs"] += _local_artifact_log(
                http, job["id"], repo, artifacts, generation=job.get("generation") or 1)
            _post_local_result(http, job, result)
            final = http("GET", "/v1/jobs/" + job["id"])[1]
            final["_placement"] = "local"
            return final, status
        if state == "pending_sync":
            placement = job.get("host") or placement
            target = job.get("ssh_host") or job.get("host") or host
            with sync_job_lock(job["id"]):
                code, latest = http("GET", "/v1/jobs/" + job["id"])
                if code == 200 and isinstance(latest, dict):
                    job = latest
                if job.get("state") == "pending_sync":
                    (sync or sync_tree)(repo, target, job["workspace"])
                    http("POST", "/v1/jobs/%s/ready" % job["id"],
                         {"workspace": job["workspace"]})
                    if not blocking:
                        _, job = http("GET", "/v1/jobs/" + job["id"])
            if not blocking:
                job["_placement"] = job.get("host") or placement
                return job, status
        remaining = deadline - clock()
        if remaining <= 0:
            job["_placement"] = job.get("host") or placement
            return job, status
        job = (wait or (lambda h, j, t: wait_job(h, j, t, sleep=sleep,
                                                 clock=clock)))(http, job["id"],
                                                                remaining)
