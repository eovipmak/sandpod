"""Persistent ownership and per-customer serialization for keyed site writes."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import os
import sqlite3


@dataclass(frozen=True)
class SiteOperation:
    request_hash: str
    old_root: str | None
    old_backend: str | None
    status: str


@contextmanager
def site_lock(path: str, service_user: str):
    # Site and port-app commands share the service user's Nginx config.
    # Leave the lock attached to the open description so a backend inheriting
    # the descriptor can keep it across an API process crash.
    identity = hashlib.sha256(service_user.encode()).hexdigest()
    lock = os.open(f"{path}.sites-{identity}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield lock
    finally:
        os.close(lock)


class SiteLedger:
    def __init__(self, path: str):
        self.path = path

    @contextmanager
    def _connection(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS site_operations (
                    operation_id TEXT PRIMARY KEY NOT NULL,
                    request_hash TEXT NOT NULL,
                    service_user TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    old_root TEXT,
                    old_backend TEXT,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'done'))
                )
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS site_operation_pending
                ON site_operations (service_user, domain) WHERE status = 'pending'
            """)
            yield db

    def get(self, operation_id: str) -> SiteOperation | None:
        with self._connection() as db:
            row = db.execute("""
                SELECT request_hash, old_root, old_backend, status
                FROM site_operations WHERE operation_id = ?
            """, (operation_id,)).fetchone()
        return SiteOperation(*row) if row is not None else None

    def claim(self, operation_id: str, request_hash: str, service_user: str, domain: str,
              old_root: str | None, old_backend: str | None) -> bool:
        with self._connection() as db:
            result = db.execute("""
                INSERT OR IGNORE INTO site_operations
                (operation_id, request_hash, service_user, domain, old_root, old_backend, status)
                VALUES (?, ?, ?, ?, ?, ?, 'pending')
            """, (operation_id, request_hash, service_user, domain, old_root, old_backend))
            return result.rowcount == 1

    def finish(self, operation_id: str):
        with self._connection() as db:
            db.execute("UPDATE site_operations SET status = 'done' WHERE operation_id = ?", (operation_id,))
