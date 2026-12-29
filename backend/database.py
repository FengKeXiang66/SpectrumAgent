"""SQLite connections always enforce references (TASK-04 §4.1)."""
from contextlib import contextmanager
import sqlite3
from contextvars import ContextVar
from pathlib import Path


# Bound only while advancing a server-owned agent request. No global session.
write_guard = ContextVar('write_guard', default=None)


@contextmanager
def guarded_by(binding):
    token = write_guard.set(binding)
    try:
        yield
    finally:
        write_guard.reset(token)


class GuardedConnection(sqlite3.Connection):
    def execute(self, sql, parameters=(), /):
        command = sql.strip().upper()
        if command in ('COMMIT', 'END'):
            self.check_write()
        cursor = super().execute(sql, parameters)
        if command in ('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE'):
            self.binding.verify(self)
        return cursor

    def check_write(self):
        if self.in_transaction and self.total_changes:
            self.binding.verify(self)

    def commit(self):
        self.check_write()
        super().commit()

    def __exit__(self, kind, value, tb):
        if kind is None:
            try:
                self.check_write()
            except BaseException:
                self.rollback()
                raise
        return super().__exit__(kind, value, tb)



def open_database(path, *, timeout=5):
    from spectrumagent.storage.guard import for_database
    guard = for_database(path)
    target = guard.resolve_write(path, kind="DATABASE_OPEN")
    binding = write_guard.get()
    if binding and Path(path) == Path(binding.database):
        connection = sqlite3.connect(target, timeout=timeout, factory=GuardedConnection)
        connection.binding = binding
    else:
        connection = sqlite3.connect(target, timeout=timeout)
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


@contextmanager
def connect_database(path, *, timeout=5):
    connection = open_database(path, timeout=timeout)
    try:
        with connection:
            yield connection
        if connection.total_changes:
            from spectrumagent.storage.workspaces import persist_committed
            persist_committed(path)
    finally:
        connection.close()
