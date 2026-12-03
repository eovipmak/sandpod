"""Durable results for explicitly keyed provisioning requests."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import os
import sqlite3
import uuid


# Pending work from another process may have changed the host before dying.
PROCESS_ID = uuid.uuid4().hex


@dataclass(frozen=True)
class Operation:
    request_hash: str
    job_id: str
    status: str
    instance: str
    resumable: bool
    interrupted: bool


class ProvisionLedger:
    def __init__(self, path: str):
        self.path = path

    @contextmanager
    def execution_lock(self, instance: str):
        # The backend inherits this file description, so a live CLI retains
        # the lock even if the API exits before recording completion.
        lock = os.open(f"{self.path}.provision-{instance}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield lock
        finally:
            os.close(lock)

    def is_executing(self, instance: str) -> bool:
        try:
            with self.execution_lock(instance):
                return False
        except BlockingIOError:
            return True

    @contextmanager
    def _connection(self):
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS provision_operations (
                    operation_id TEXT PRIMARY KEY NOT NULL,
                    request_hash TEXT NOT NULL,
                    instance TEXT NOT NULL,
                    web_port INTEGER,
                    ssh_port INTEGER,
                    job_id TEXT NOT NULL UNIQUE,
                    process_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'done', 'failed', 'unknown')),
                    service_user TEXT,
                    resumable INTEGER NOT NULL DEFAULT 0 CHECK (resumable IN (0, 1))
                )
            """)
            self._migrate(db)
            yield db

    @staticmethod
    def _migrate(db):
        add = {
            "service_user": "ALTER TABLE provision_operations ADD COLUMN service_user TEXT",
            "resumable": "ALTER TABLE provision_operations ADD COLUMN resumable INTEGER NOT NULL DEFAULT 0 "
                         "CHECK (resumable IN (0, 1))",
        }
        columns = {row[1] for row in db.execute("PRAGMA table_info(provision_operations)")}
        if add.keys() - columns:
            db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in db.execute("PRAGMA table_info(provision_operations)")}
            for name, statement in add.items():
                if name not in columns:
                    db.execute(statement)
            db.commit()

    def get(self, operation_id: str) -> Operation | None:
        with self._connection() as db:
            row = db.execute("""
                SELECT request_hash, job_id, process_id, status, instance, resumable
                FROM provision_operations WHERE operation_id = ?
            """, (operation_id,)).fetchone()
        if row is None:
            return None
        request_hash, job_id, process_id, status, instance, resumable = row
        return Operation(request_hash, job_id, status, instance, bool(resumable), process_id != PROCESS_ID)

    def claim(self, operation_id: str, request_hash: str, instance: str,
              web_port: int | None, ssh_port: int | None, job_id: str,
              *, service_user: str | None = None, resumable: bool = False) -> bool:
        with self._connection() as db:
            # Keep indeterminate and failed allocations reserved. Failure may follow a
            # partial mutation. Completed allocations are tracked by the host registry.
            db.execute("BEGIN IMMEDIATE")
            conflict = db.execute("""
                SELECT 1 FROM provision_operations
                WHERE operation_id = ? OR (
                    status IN ('pending', 'unknown', 'failed')
                    AND (instance = ? OR service_user = ? OR web_port IN (?, ?) OR ssh_port IN (?, ?))
                ) LIMIT 1
            """, (operation_id, instance, service_user, web_port, ssh_port, web_port, ssh_port)).fetchone()
            if conflict:
                return False
            db.execute("""
                INSERT INTO provision_operations
                (operation_id, request_hash, instance, web_port, ssh_port, job_id, process_id, status,
                 service_user, resumable)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """, (operation_id, request_hash, instance, web_port, ssh_port, job_id, PROCESS_ID,
                  service_user, resumable))
        return True

    def requeue(self, operation_id: str, previous_job: str, job_id: str) -> bool:
        with self._connection() as db:
            result = db.execute("""
                UPDATE provision_operations SET job_id = ?, process_id = ?, status = 'pending'
                WHERE operation_id = ? AND job_id = ? AND resumable = 1 AND status IN ('pending', 'unknown')
            """, (job_id, PROCESS_ID, operation_id, previous_job))
            return result.rowcount == 1

    def finish(self, operation_id: str, job_id: str, exit_code: int | None, *, resumable: bool = False):
        if exit_code == 0:
            status = "done"
        elif exit_code is None or (resumable and exit_code != 2):
            status = "unknown"
        else:
            status = "failed"
        with self._connection() as db:
            db.execute("""
                UPDATE provision_operations SET status = ?
                WHERE operation_id = ? AND job_id = ? AND process_id = ? AND status = 'pending'
            """, (status, operation_id, job_id, PROCESS_ID))
