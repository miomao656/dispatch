"""SQLite persistence for jobs and hosts."""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
  name TEXT PRIMARY KEY,
  ssh_host TEXT NOT NULL DEFAULT '',
  labels TEXT NOT NULL,
  slots INTEGER NOT NULL,
  token TEXT NOT NULL,
  uid INTEGER NOT NULL DEFAULT 1000,
  workspace_root TEXT NOT NULL DEFAULT '',
  backend TEXT NOT NULL DEFAULT 'docker',
  protocol INTEGER NOT NULL DEFAULT 1,
  inventory TEXT NOT NULL DEFAULT '{}',
  running TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'ready',
  last_seen REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  repo TEXT NOT NULL,
  repo_path TEXT NOT NULL DEFAULT '',
  cmd TEXT NOT NULL,
  image TEXT NOT NULL,
  needs TEXT NOT NULL,
  env TEXT NOT NULL DEFAULT '{}',
  services TEXT NOT NULL DEFAULT '[]',
  install TEXT NOT NULL DEFAULT '[]',
  services_state TEXT NOT NULL DEFAULT '[]',
  requested TEXT NOT NULL,
  requested_host TEXT NOT NULL DEFAULT '',
  tree_id TEXT NOT NULL,
  caches TEXT NOT NULL,
  artifact_patterns TEXT NOT NULL DEFAULT '[]',
  artifacts TEXT NOT NULL DEFAULT '[]',
  test_summary TEXT,
  idempotency_key TEXT NOT NULL DEFAULT '',
  cpus REAL,
  memory_mb INTEGER,
  state TEXT NOT NULL,
  cancel_ack INTEGER NOT NULL DEFAULT 1,
  host TEXT,
  ssh_host TEXT NOT NULL DEFAULT '',
  workspace TEXT,
  exit_code INTEGER,
  duration REAL,
  attempts INTEGER NOT NULL DEFAULT 0,
  generation INTEGER NOT NULL DEFAULT 1,
  cache_hit INTEGER NOT NULL DEFAULT 0,
  timeout_s INTEGER NOT NULL DEFAULT 600,
  client_platform TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL,
  updated REAL NOT NULL,
  synced_at REAL,
  started_at REAL,
  finished_at REAL,
  lease_until REAL NOT NULL DEFAULT 0,
  logs TEXT NOT NULL DEFAULT '',
  error TEXT
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE INDEX IF NOT EXISTS jobs_host ON jobs(host);
"""

TERMINAL = ("done", "failed", "cancelled")


def _dict(row):
    return dict(row) if row is not None else None


class Store:
    """Thin, thread-safe wrapper around one SQLite connection."""

    def __init__(self, path=":memory:"):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._db.commit()
        self._migrate()
        self._job_columns = [row[1] for row in self._db.execute("PRAGMA table_info(jobs)")]

    def _migrate(self):
        """Additive migrations for databases created by older versions."""
        with self._lock:
            cols = {row[1] for row in self._db.execute("PRAGMA table_info(hosts)")}
            if "ssh_host" not in cols:
                self._db.execute(
                    "ALTER TABLE hosts ADD COLUMN ssh_host TEXT NOT NULL DEFAULT ''")
                self._db.execute("UPDATE hosts SET ssh_host=name WHERE ssh_host=''")
                self._db.commit()
            if "workspace_root" not in cols:
                self._db.execute(
                    "ALTER TABLE hosts ADD COLUMN workspace_root TEXT NOT NULL DEFAULT ''")
                self._db.commit()
            if "backend" not in cols:
                self._db.execute(
                    "ALTER TABLE hosts ADD COLUMN backend TEXT NOT NULL DEFAULT 'native'")
                # The ALTER default is atomic: legacy rows never pass through a
                # transient docker state if the process crashes here.
                self._db.commit()
            if "protocol" not in cols:
                self._db.execute(
                    "ALTER TABLE hosts ADD COLUMN protocol INTEGER NOT NULL DEFAULT 1")
                self._db.commit()
            if "inventory" not in cols:
                self._db.execute(
                    "ALTER TABLE hosts ADD COLUMN inventory TEXT NOT NULL DEFAULT '{}'")
                self._db.commit()
            if "running" not in cols:
                self._db.execute(
                    "ALTER TABLE hosts ADD COLUMN running TEXT NOT NULL DEFAULT '[]'")
                self._db.commit()
            job_cols = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
            if "ssh_host" not in job_cols:
                self._db.execute(
                    "ALTER TABLE jobs ADD COLUMN ssh_host TEXT NOT NULL DEFAULT ''")
                self._db.execute(
                    "UPDATE jobs SET ssh_host=host WHERE ssh_host='' AND host IS NOT NULL")
                self._db.commit()
            if "requested_host" not in job_cols:
                self._db.execute(
                    "ALTER TABLE jobs ADD COLUMN requested_host TEXT NOT NULL DEFAULT ''")
                self._db.commit()
            if "repo_path" not in job_cols:
                self._db.execute(
                    "ALTER TABLE jobs ADD COLUMN repo_path TEXT NOT NULL DEFAULT ''")
                self._db.commit()
            if "cancel_ack" not in job_cols:
                self._db.execute(
                    "ALTER TABLE jobs ADD COLUMN cancel_ack INTEGER NOT NULL DEFAULT 1")
                self._db.execute(
                    "UPDATE jobs SET cancel_ack=0 "
                    "WHERE state='cancelled' AND host IS NOT NULL")
                job_cols.add("cancel_ack")
            for name, ddl in (
                ("artifact_patterns", "TEXT NOT NULL DEFAULT '[]'"),
                ("artifacts", "TEXT NOT NULL DEFAULT '[]'"),
                ("test_summary", "TEXT"),
                ("idempotency_key", "TEXT NOT NULL DEFAULT ''"),
                ("cpus", "REAL"),
                ("memory_mb", "INTEGER"),
                ("env", "TEXT NOT NULL DEFAULT '{}'"),
                ("services", "TEXT NOT NULL DEFAULT '[]'"),
                ("install", "TEXT NOT NULL DEFAULT '[]'"),
                ("services_state", "TEXT NOT NULL DEFAULT '[]'"),
                ("generation", "INTEGER NOT NULL DEFAULT 1"),
                ("synced_at", "REAL"),
                ("started_at", "REAL"),
                ("finished_at", "REAL"),
                ("client_platform", "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in job_cols:
                    self._db.execute("ALTER TABLE jobs ADD COLUMN %s %s" % (name, ddl))
            self._db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS jobs_idempotency "
                "ON jobs(idempotency_key) WHERE idempotency_key != ''")
            self._db.commit()

    def _write(self, sql, args=()):
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _read(self, sql, args=()):
        with self._lock:
            return [_dict(r) for r in self._db.execute(sql, args)]

    # -- hosts ---------------------------------------------------------
    def add_host(self, name, labels, slots, token, uid=1000, workspace_root="",
                 ssh_host="", backend="docker"):
        if backend not in ("docker", "native"):
            raise ValueError("backend must be docker or native")
        labels_json = json.dumps(sorted(set(labels)))
        try:
            self._write(
                "INSERT INTO hosts(name, ssh_host, labels, slots, token, uid, workspace_root, backend) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (name, ssh_host or name, labels_json, int(slots), token, int(uid),
                 workspace_root or "", backend))
        except sqlite3.IntegrityError:
            raise ValueError("host %r already exists" % name)
        return self.get_host(name)

    def get_host(self, name):
        rows = self._read("SELECT * FROM hosts WHERE name=?", (name,))
        return rows[0] if rows else None

    def list_hosts(self):
        return self._read("SELECT * FROM hosts ORDER BY name")

    def set_host_token(self, name, token):
        self._write("UPDATE hosts SET token=? WHERE name=?", (token, name))
        return self.get_host(name)

    def update_host(self, name, **fields):
        allowed = {"ssh_host", "labels", "slots", "uid", "workspace_root"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError("cannot update %s" % sorted(bad))
        if not fields:
            return self.get_host(name)
        if "labels" in fields:
            fields["labels"] = json.dumps(sorted(set(fields["labels"])))
        sets = ",".join("%s=?" % key for key in fields)
        args = list(fields.values()) + [name]
        self._write("UPDATE hosts SET %s WHERE name=?" % sets, args)
        return self.get_host(name)

    def delete_host(self, name):
        self._write("DELETE FROM hosts WHERE name=?", (name,))
        return True

    def set_host_status(self, name, status):
        if status not in ("ready", "draining"):
            raise ValueError("bad host status %r" % status)
        self._write("UPDATE hosts SET status=? WHERE name=?", (status, name))
        return self.get_host(name)

    def touch_host(self, name, now, workspace_root=None, backend=None, protocol=None,
                   running=None, inventory=None):
        if backend is not None and backend not in ("docker", "native"):
            raise ValueError("backend must be docker or native")
        if protocol is not None and (isinstance(protocol, bool)
                                     or not isinstance(protocol, int)):
            raise ValueError("protocol must be an integer")
        fields = {"last_seen": now}
        if workspace_root:
            fields["workspace_root"] = workspace_root
        if backend is not None:
            fields["backend"] = backend
        if protocol is not None:
            fields["protocol"] = protocol
        if running is not None:
            fields["running"] = json.dumps(sorted(set(running)))
        if inventory is not None:
            fields["inventory"] = json.dumps(inventory, sort_keys=True)
        sets = ",".join("%s=?" % key for key in fields)
        self._write("UPDATE hosts SET %s WHERE name=?" % sets,
                    list(fields.values()) + [name])

    # -- jobs ----------------------------------------------------------
    def create_job(self, job):
        now = time.time()
        job = dict(job)
        defaults = {"needs": "[]", "requested": "auto", "requested_host": "", "repo_path": "",
                    "tree_id": "", "caches": "[]", "artifact_patterns": "[]",
                    "env": "{}", "services": "[]", "install": "[]",
                    "services_state": "[]", "generation": 1,
                    "artifacts": "[]", "test_summary": None, "idempotency_key": "",
                    "cpus": None, "memory_mb": None,
                    "state": "queued", "cancel_ack": 1, "host": None, "ssh_host": "",
                    "workspace": None, "timeout_s": 600, "client_platform": "",
                    "created": now, "updated": now, "synced_at": None,
                    "started_at": None, "finished_at": None,
                    "lease_until": 0, "attempts": 0,
                    "cache_hit": 0, "exit_code": None, "duration": None, "logs": "",
                    "error": None}
        for key, value in defaults.items():
            job.setdefault(key, value)
        cols = ("id", "repo", "repo_path", "cmd", "image", "needs", "env", "services", "install",
                "services_state", "generation",
                "requested", "requested_host",
                "tree_id", "caches", "artifact_patterns", "artifacts", "test_summary",
                "idempotency_key", "cpus", "memory_mb",
                "state", "cancel_ack", "host", "ssh_host", "workspace", "timeout_s",
                "client_platform", "created",
                "updated", "synced_at", "started_at", "finished_at", "lease_until",
                "attempts", "cache_hit", "exit_code", "duration", "logs", "error")
        values = [job.get(c) for c in cols]
        placeholders = ",".join("?" for _ in cols)
        self._write("INSERT INTO jobs(%s) VALUES(%s)" % (",".join(cols), placeholders), values)
        return self.get_job(job["id"])

    def get_job(self, job_id):
        rows = self._read("SELECT * FROM jobs WHERE id=?", (job_id,))
        return rows[0] if rows else None

    def list_jobs(self):
        return self._read("SELECT * FROM jobs ORDER BY created")

    @staticmethod
    def _job_where(repo=None, repo_path=None, state=None, host=None, since=None):
        clauses, args = [], []
        for column, value in (("repo", repo), ("repo_path", repo_path),
                              ("state", state), ("host", host)):
            if value:
                clauses.append(column + "=?")
                args.append(value)
        if since is not None:
            clauses.append("created >= ?")
            args.append(float(since))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, args

    def _job_select(self):
        columns = ", ".join(column for column in self._job_columns if column != "logs")
        return ("SELECT %s, CASE WHEN state='failed' THEN logs ELSE '' END AS logs "
                "FROM jobs" % columns)

    def query_jobs_meta(self, *, repo=None, repo_path=None, state=None, host=None, since=None):
        """Return matching jobs without log content, for ordering before a slice."""
        where, args = self._job_where(repo, repo_path, state, host, since)
        columns = ", ".join(column for column in self._job_columns if column != "logs")
        return self._read("SELECT %s FROM jobs%s" % (columns, where), args)

    def jobs_with_logs(self, job_ids):
        """Fetch selected jobs in the given order; logs only for failed rows."""
        ids = list(job_ids)
        if not ids:
            return []
        rows = self._read(
            self._job_select() + " WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)
        by_id = {row["id"]: row for row in rows}
        return [by_id[job_id] for job_id in ids if job_id in by_id]

    def query_jobs(self, *, repo=None, repo_path=None, state=None, host=None, since=None,
                   order="asc", limit=None):
        """Return matching jobs ordered by created/id, without logs for non-failed rows."""
        where, args = self._job_where(repo, repo_path, state, host, since)
        direction = "DESC" if order == "desc" else "ASC"
        sql = (self._job_select() + where + " ORDER BY created %s, id %s"
               % (direction, direction))
        if limit is not None:
            sql += " LIMIT ?"
            args = args + [int(limit)]
        return self._read(sql, args)

    def count_jobs(self, *, repo=None, repo_path=None, state=None, host=None, since=None):
        where, args = self._job_where(repo, repo_path, state, host, since)
        rows = self._read("SELECT COUNT(*) AS n FROM jobs" + where, args)
        return int(rows[0]["n"])

    def job_state_counts(self):
        rows = self._read("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")
        return {row["state"]: int(row["n"]) for row in rows}

    def update_job(self, job_id, **fields):
        if not fields:
            return self.get_job(job_id)
        allowed = {"state", "host", "ssh_host", "workspace", "exit_code", "duration",
                   "attempts", "cache_hit", "lease_until", "logs", "error", "updated",
                   "tree_id", "artifacts", "test_summary", "idempotency_key", "synced_at",
                   "started_at", "finished_at", "cancel_ack", "generation", "services_state",
                   "install"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError("cannot update %s" % sorted(bad))
        sets = ",".join("%s=?" % k for k in fields)
        args = list(fields.values()) + [job_id]
        self._write("UPDATE jobs SET %s WHERE id=?" % sets, args)
        return self.get_job(job_id)

    def running_count(self, host):
        rows = self._read("SELECT COUNT(*) AS n FROM jobs WHERE host=? AND state='running'", (host,))
        return int(rows[0]["n"])

    def find_idempotent(self, key):
        if not key:
            return None
        rows = self._read("SELECT * FROM jobs WHERE idempotency_key=?", (key,))
        return rows[0] if rows else None

    def find_cache(self, tree_id, cmd_json, image, needs_json, now, ttl, repo,
                   env_json="{}", services_json="[]", caches_json="[]", cpus=None,
                   memory_mb=None, install_json="[]"):
        rows = self._read(
            "SELECT * FROM jobs WHERE repo=? AND tree_id=? AND cmd=? AND image=? "
            "AND needs=? AND env=? AND services=? AND install=? AND caches=? "
            "AND cpus IS ? AND memory_mb IS ? "
            "AND exit_code=0 AND state='done' AND updated >= ? ORDER BY updated DESC LIMIT 1",
            (repo, tree_id, cmd_json, image, needs_json, env_json, services_json,
             install_json, caches_json, cpus, memory_mb, now - ttl))
        return rows[0] if rows else None

    def claim_ready(self, job_id, host, now, ttl):
        """Atomically move a ready job to running; True when this caller won the race."""
        cur = self._write(
            "UPDATE jobs SET state='running', lease_until=?, updated=?, started_at=? "
            "WHERE id=? AND state='ready'",
            (now + ttl, now, now, job_id))
        return cur.rowcount == 1

    def assign_queued(self, job_id, host, workspace, now, ssh_host=""):
        cur = self._write(
            "UPDATE jobs SET state='pending_sync', host=?, ssh_host=?, workspace=?, "
            "updated=?, synced_at=NULL, started_at=NULL "
            "WHERE id=? AND state='queued'",
            (host, ssh_host or host, workspace, now, job_id))
        return cur.rowcount == 1

    def update_job_cas(self, job_id, expected, fields, now):
        """Update only if the row still matches *expected* (compare-and-set)."""
        allowed = {"state", "host", "ssh_host", "workspace", "exit_code", "duration",
                   "attempts", "cache_hit", "lease_until", "logs", "error", "updated",
                   "tree_id", "artifacts", "test_summary", "idempotency_key", "synced_at",
                   "started_at", "finished_at", "cancel_ack", "generation", "services_state",
                   "install"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError("cannot update %s" % sorted(bad))
        clauses = ["id=?"]
        args = [job_id]
        for key, value in expected.items():
            clauses.append("%s=?" % key)
            args.append(value)
        updates = dict(fields)
        updates["updated"] = now
        sets = ",".join("%s=?" % key for key in updates)
        cur = self._write("UPDATE jobs SET %s WHERE %s" % (sets, " AND ".join(clauses)),
                          list(updates.values()) + args)
        return self.get_job(job_id) if cur.rowcount == 1 else None

    def requeue_job(self, job_id, expected_state, now):
        """Atomically requeue a terminal job only while it is acknowledged."""
        cur = self._write(
            "UPDATE jobs SET state='queued', exit_code=NULL, duration=NULL, attempts=0, "
            "generation=generation+1, services_state='[]', "
            "cache_hit=0, logs='', error=NULL, lease_until=0, host=NULL, ssh_host='', "
            "workspace=NULL, updated=?, artifacts='[]', test_summary=NULL, "
            "idempotency_key='', synced_at=NULL, started_at=NULL, finished_at=NULL, "
            "cancel_ack=1 WHERE id=? AND state=? AND cancel_ack=1",
            (now, job_id, expected_state))
        return self.get_job(job_id) if cur.rowcount == 1 else None

    def ack_cancel(self, job_id, now, stale_before):
        """Atomically acknowledge a cancelled job unless its worker is live."""
        cur = self._write(
            "UPDATE jobs SET cancel_ack=1, updated=? WHERE id=? AND state='cancelled' "
            "AND (cancel_ack=1 OR host IS NULL OR host='' OR NOT EXISTS ("
            "SELECT 1 FROM hosts h WHERE h.name=jobs.host AND h.last_seen >= ?))",
            (now, job_id, stale_before))
        return self.get_job(job_id) if cur.rowcount == 1 else None

    def purge_terminal(self, before):
        cur = self._write(
            "DELETE FROM jobs WHERE state IN ('done','failed','cancelled') AND updated < ?",
            (before,))
        return cur.rowcount

    def close(self):
        with self._lock:
            self._db.close()
