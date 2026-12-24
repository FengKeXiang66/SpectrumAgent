"""A process stamp can veto recovery. It is never a grant to run work."""
import os
from uuid import uuid4

EXECUTOR = f'{os.getpid()}:{uuid4().hex}'


def register_engine(database, boot_id):
    """Legacy startup sweeps lack per-row owners. Skip them if another engine may still run."""
    from backend.database import connect_database
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS engine_instance (boot_id TEXT PRIMARY KEY, executor TEXT NOT NULL)')
        peers = db.execute('SELECT DISTINCT executor FROM engine_instance').fetchall()
        exclusive = not any(may_be_active(row[0]) for row in peers)
        db.execute('INSERT OR IGNORE INTO engine_instance VALUES (?,?)', (boot_id, EXECUTOR))
        return exclusive


def may_be_active(executor):
    if not executor:
        return False  # legacy receipts used the original startup protocol
    from spectrumagent.actions.service import process_alive
    pid, _, token = str(executor).partition(':')
    if not pid.isdecimal() or not 0 < int(pid) < 2**31 or not token:
        return True
    return process_alive(executor)
