"""SQLite access. One short-lived connection per operation; writes use BEGIN IMMEDIATE so
claims and result acceptance are serialized and atomic (single-coordinator assumption)."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, client_id TEXT NOT NULL, idem_key TEXT NOT NULL,
  spec_hash TEXT NOT NULL, spec_json TEXT NOT NULL,
  task_type TEXT NOT NULL, task_schema INTEGER NOT NULL, priority INTEGER NOT NULL,
  state TEXT NOT NULL, created_at REAL NOT NULL, queued_since REAL NOT NULL,
  not_before REAL NOT NULL DEFAULT 0,
  attempt_count INTEGER NOT NULL DEFAULT 0, reject_count INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL, current_attempt_id TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  outputs_json TEXT, error_json TEXT, decision_json TEXT, finished_at REAL,
  UNIQUE(client_id, idem_key));
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, not_before);
CREATE TABLE IF NOT EXISTS attempts(
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, worker_id TEXT NOT NULL,
  task_type TEXT NOT NULL, location TEXT NOT NULL, lease_token TEXT NOT NULL,
  state TEXT NOT NULL, started_at REAL NOT NULL, lease_expires_at REAL NOT NULL,
  finished_at REAL, error_json TEXT, measurements_json TEXT,
  exec_s REAL, bytes_in INTEGER, bytes_out INTEGER, xfer_in_s REAL, xfer_out_s REAL);
CREATE INDEX IF NOT EXISTS attempts_state ON attempts(state, lease_expires_at);
CREATE INDEX IF NOT EXISTS attempts_job ON attempts(job_id);
CREATE INDEX IF NOT EXISTS attempts_hist ON attempts(task_type, location, state, finished_at);
CREATE TABLE IF NOT EXISTS workers(
  id TEXT PRIMARY KEY, location TEXT NOT NULL, platform TEXT NOT NULL, arch TEXT NOT NULL,
  registration_json TEXT NOT NULL, state TEXT NOT NULL, admin_disabled INTEGER NOT NULL DEFAULT 0,
  last_seen REAL NOT NULL, registered_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS artifacts(
  id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL,
  size INTEGER NOT NULL, created_at REAL NOT NULL, role TEXT NOT NULL,
  job_id TEXT, attempt_id TEXT);
CREATE INDEX IF NOT EXISTS artifacts_attempt ON artifacts(attempt_id);
"""


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            c.execute("INSERT OR IGNORE INTO meta VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    @contextmanager
    def read(self):
        c = self._connect()
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def tx(self):
        """Serialized write transaction; commits on success, rolls back on any exception."""
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")
        finally:
            c.close()
